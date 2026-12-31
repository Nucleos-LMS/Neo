"""An app's own UI, served from the app's own origin — the contract.

Phase 3 of making apps first-class. The point of this file
is the ISOLATION, because the feature's whole reason for existing is that app
UI is code somebody in the org wrote and nobody reviewed:

* ``/t/…`` is refused on Neo's hostname. There is no configuration in which
  an app's HTML is same-origin with Neo's session cookie and its API.
* On an app's hostname NOTHING but ``/t/…`` answers — no ``/api``, no SPA, no
  OAuth callback — and the Cookie header is taken away before a session could
  be built from it.
* A capability token names (slug, viewer); it is not the authorization. The
  answer to "may this viewer see this app?" is re-asked against the live
  record on every request, so a revoked share stops the NEXT image load
  rather than waiting for an expiry.
* One app's token is useless on another app's hostname, and one viewer's
  ``scope=user`` data is unreachable with another viewer's token.

The storage caps (path shapes, extensions) are pinned here too: they are the
blast radius, not housekeeping.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import re

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse as _JSON  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

pytestmark = pytest.mark.usefixtures("settings_there")

OWNER = "blair@example.com"
OTHER = "drew@example.com"
STRANGER = "mallory@example.com"

HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"
APP = "acme_expense"
APP_HOST = "acme-expense.apps.echo.test"   # underscore -> hyphen, losslessly
OTHER_APP = "beta_tool"
OTHER_HOST = "beta-tool.apps.echo.test"

# kind "app": UI files may only live on a user-generated app record —
# put_file refuses every connection kind (taxonomy split).
SPEC = {"slug": APP, "display_name": "Acme Expense", "kind": "app",
        "identity_mode": "org", "category": "Finance",
        "egress_domains": ["acme.com"]}
SPEC2 = {"slug": OTHER_APP, "display_name": "Beta Tool", "kind": "app",
         "identity_mode": "org", "category": "Finance"}

PAGE = b"<!doctype html><title>Acme</title><h1>hello</h1>"


def _seed_user(org_apps, email: str, role: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (uuid.uuid4().hex, email, role, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    """Two private apps on a throwaway DB, a configured apps host, and a
    swappable signed-in identity for the Echo-host routes."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "appui.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-app-ui")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)

    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)
    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)

    for email in (OWNER, OTHER, STRANGER):
        _seed_user(org_apps, email, "member")
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    org_apps.add_app(dict(SPEC2), created_by=OWNER)
    app_ui_mod.put_file(APP, "index.html", PAGE, actor=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(ui_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)

    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    def as_user(email):
        who["email"] = email
        return client

    return type("Api", (), {
        "as_user": staticmethod(as_user), "client": client,
        "apps": org_apps, "ui": app_ui_mod, "routes": ui_routes,
        "token": staticmethod(lambda slug, viewer: ui_routes.mint_token(slug, viewer)),
    })


def _on(api, host: str, path: str, **kw):
    return api.client.get(f"https://{host}{path}", **kw)


_SNAP_TAG = re.compile(rb'<script data-neo-snapshot="[^"]*">.*?</script>', re.S)


def _page(r) -> bytes:
    """What the app shipped: the served body minus Neo's snapshot script."""
    return _SNAP_TAG.sub(b"", r.content)


# --- the invariant: an app is never same-origin with Neo -------------------


def test_token_paths_are_refused_on_echos_own_host(api):
    tok = api.token(APP, OWNER)
    r = _on(api, ECHO_HOST, f"/t/{tok}/index.html")
    assert r.status_code == 404
    assert PAGE not in r.content


def test_nothing_but_token_paths_answers_on_an_app_host(api):
    for path in ("/", "/api/settings", "/app/", "/login", "/static/x.js"):
        assert _on(api, APP_HOST, path).status_code == 404, path


def test_the_cookie_header_is_gone_before_a_session_could_be_built(api):
    """Directly on the middleware, so the guarantee is pinned to the layer
    that makes it rather than to a route that happens not to read cookies."""
    async def probe(request):
        return _JSON({"cookie": request.headers.get("cookie")})

    mini = Starlette(routes=[Route("/t/probe", probe), Route("/other", probe)])
    mini.add_middleware(api.routes.AppHostMiddleware)
    c = TestClient(mini, base_url=f"https://{ECHO_HOST}")
    hdrs = {"cookie": "vulcan_session=stolen"}

    r = c.get(f"https://{APP_HOST}/t/probe", headers=hdrs)
    assert r.status_code == 200 and r.json()["cookie"] is None

    assert c.get(f"https://{APP_HOST}/other", headers=hdrs).status_code == 404
    assert c.get(f"https://{ECHO_HOST}/t/probe", headers=hdrs).status_code == 404

    r = c.get(f"https://{ECHO_HOST}/other", headers=hdrs)
    assert r.status_code == 200 and r.json()["cookie"] == "vulcan_session=stolen"


@pytest.mark.parametrize("host", [
    APP_HOST, APP_HOST.upper(), APP_HOST + ".", APP_HOST + ":443", APP_HOST + ".:443",
    "nobody.apps.echo.test"])
def test_an_app_host_a_script_may_look_at_holds_nothing_of_neo(api, host):
    """The other half of the browser guard. ``public_urls.neo_address`` lets a
    leased script look at an app's own page, on the ground that no page and no
    session of Neo is there. So every spelling it lets through must be one this
    server knows as an app's, also when the person's session cookie comes along."""
    from neo.core import public_urls
    assert public_urls.neo_address(f"https://{host}/") == ""
    hdrs = {"host": host, "cookie": "vulcan_session=stolen", "accept": "text/html",
            "sec-fetch-dest": "document"}
    for path in ("/", "/app/", "/app/tasks/7", "/login", "/approve/x", "/api/settings", "/api/me",
                 "/static/x.js", "/t", "/t/", "/t/../login", "/t/%2e%2e/api/settings"):
        r = _on(api, ECHO_HOST, path, headers=hdrs, follow_redirects=False)
        assert r.status_code in (302, 404), path
        assert r.status_code == 404 or r.headers["location"].startswith(f"https://{ECHO_HOST}/login"), path
        assert "set-cookie" not in r.headers, path
        if path.startswith("/t"):       # the general "not found" page: the same for anybody
            bare = _on(api, ECHO_HOST, path, headers={**hdrs, "cookie": ""}, follow_redirects=False)
            assert r.content == bare.content and OWNER.encode() not in r.content, path
        else:
            assert b"<" not in r.content, path
    r = _on(api, ECHO_HOST, f"/t/{api.token(APP, OWNER)}/index.html", headers=hdrs, follow_redirects=False)
    assert "set-cookie" not in r.headers
    assert (r.status_code, _page(r)) == (200, PAGE) if "acme" in host.lower() else r.status_code in (302, 404)


@pytest.mark.parametrize("host", [ECHO_HOST, "ECHO.TEST", "echo.test.", "echo.test:8443"])
def test_where_neo_does_answer_a_script_may_not_look(api, host):
    from neo.core import public_urls
    assert public_urls.neo_address(f"https://{host}/login") == "neo"
    assert b"<" in _on(api, ECHO_HOST, "/login", headers={"host": host}).content


def test_an_unset_template_turns_the_feature_off_rather_than_down(api, monkeypatch):
    monkeypatch.delenv("ECHO_APPS_HOST_TEMPLATE")
    assert api.routes.host_template() is None
    assert api.routes.app_url(APP, OWNER) is None
    tok = api.token(APP, OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 404
    assert _on(api, ECHO_HOST, f"/t/{tok}/index.html").status_code == 404
    r = api.as_user(OWNER).post(f"/api/apps/{APP}/ui/token")
    assert r.status_code == 503
    assert r.json()["error"] == "apps_host_not_configured"


def test_a_shared_apps_host_is_refused_because_it_isnt_isolation(api, monkeypatch):
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "apps.echo.test")
    assert api.routes.host_template() is None


# --- the token is a capability, not the authorization ----------------------


def test_the_owner_can_open_the_app_on_its_own_host(api):
    tok = api.token(APP, OWNER)
    r = _on(api, APP_HOST, f"/t/{tok}/index.html")
    assert r.status_code == 200
    assert _page(r) == PAGE
    assert r.headers["content-type"].startswith("text/html")


def test_a_bare_token_url_redirects_to_the_entry_page(api):
    tok = api.token(APP, OWNER)
    r = api.client.get(f"https://{APP_HOST}/t/{tok}/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == f"/t/{tok}/index.html"
    # The 302 itself must carry the app's CSP: browsers enforce
    # frame-ancestors on redirect responses, and a redirect with no CSP of
    # its own inherits the global frame-ancestors 'none' — which blocks the
    # SPA's iframe before the entry page is ever fetched.
    csp = r.headers["content-security-policy"]
    assert f"frame-ancestors https://{ECHO_HOST}" in csp
    assert "frame-ancestors 'none'" not in csp


def test_one_apps_token_is_useless_on_another_apps_host(api):
    api.ui.put_file(OTHER_APP, "index.html", b"<h1>beta</h1>", actor=OWNER)
    tok = api.token(APP, OWNER)
    assert _on(api, OTHER_HOST, f"/t/{tok}/index.html").status_code == 404
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 200


def test_a_stranger_holding_a_token_gets_nothing(api):
    assert _on(api, APP_HOST, f"/t/{api.token(APP, STRANGER)}/index.html"
               ).status_code == 404


def test_revoking_a_share_stops_the_very_next_request(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    tok = api.token(APP, OTHER)          # minted while the share was live
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 200
    api.apps.revoke_share(APP, OTHER, actor=OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 404


def test_deleting_the_app_takes_its_pages_and_data_with_it(api):
    tok = api.token(APP, OWNER)
    api.client.put(f"https://{APP_HOST}/t/{tok}/_echo/data/seen", content="42")
    api.apps.remove_app(APP)
    assert api.ui.list_files(APP) == []
    assert api.ui.data_keys(APP, viewer=OWNER) == []
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 404


def test_an_expired_token_is_not_an_open_door(api, monkeypatch):
    tok = api.token(APP, OWNER)
    monkeypatch.setattr(api.routes, "TOKEN_MAX_AGE", -1)
    assert api.routes.read_token(tok) is None
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 404


# --- signing out of Neo ends an already-open app tab too -------------------
#
# After signing out of Neo, an app link that is already open must stop
# loading. A 12h capability token would otherwise outlive the session that
# minted it. revoke_app_tokens() gives logout a way to cut that off.


def test_logout_kills_a_tab_that_already_has_the_app_open(api):
    tok = api.token(APP, OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 200
    api.apps.revoke_app_tokens(OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 404


def test_a_token_minted_after_the_revocation_still_works(api):
    """The cutoff looks backward only — sign out, sign back in, open the app
    again, and the fresh token (minted after revoke_app_tokens) is good.

    The sleep crosses itsdangerous's whole-second timestamp boundary: a token
    minted in the SAME second as the revocation is deliberately treated as
    revoked too (see the comment on the `<=` in app_ui._authorized), and a
    real sign-in is never that fast anyway.
    """
    api.apps.revoke_app_tokens(OWNER)
    time.sleep(1.1)
    tok = api.token(APP, OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 200


def test_revocation_is_per_person_not_per_app(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    mine, theirs = api.token(APP, OWNER), api.token(APP, OTHER)
    api.apps.revoke_app_tokens(OWNER)
    assert _on(api, APP_HOST, f"/t/{mine}/index.html").status_code == 404
    assert _on(api, APP_HOST, f"/t/{theirs}/index.html").status_code == 200


def test_a_tampered_token_is_not_a_token(api):
    tok = api.token(APP, OWNER)
    forged = tok[:-4] + ("aaaa" if not tok.endswith("aaaa") else "bbbb")
    assert _on(api, APP_HOST, f"/t/{forged}/index.html").status_code == 404


# --- what the app page is allowed to do ------------------------------------


def test_the_page_may_be_framed_by_echo_and_by_nobody_else(api):
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    csp = r.headers["content-security-policy"]
    assert f"frame-ancestors https://{ECHO_HOST}" in csp
    assert "frame-src 'none'" in csp
    assert "x-frame-options" not in {k.lower() for k in r.headers}


def test_an_alias_host_may_frame_the_page_too(api, monkeypatch):
    # Members moved to neo.* while public_base_url stayed echo.*,
    # and every app card on Home went blank white: frame-ancestors named one
    # origin. Every origin Neo is served on must be allowed to frame it.
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", "https://neo.test, https://bad host")
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    csp = r.headers["content-security-policy"]
    assert f"frame-ancestors https://{ECHO_HOST} https://neo.test;" in csp
    assert "bad" not in csp
    tag = _SNAP_TAG.findall(r.content)[0]
    assert f'["https://{ECHO_HOST}", "https://neo.test"]'.encode() in tag


def test_off_origin_reach_is_only_what_the_record_declares(api):
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    csp = r.headers["content-security-policy"]
    assert "connect-src 'self' https://acme.com https://*.acme.com" in csp
    assert "evil.example" not in csp
    # The declared domain widens connect/img, never the framing rule.
    assert "frame-ancestors https://acme.com" not in csp


def test_an_app_that_declares_nothing_reaches_nothing(api):
    api.ui.put_file(OTHER_APP, "index.html", b"<h1>beta</h1>", actor=OWNER)
    r = _on(api, OTHER_HOST, f"/t/{api.token(OTHER_APP, OWNER)}/index.html")
    assert "connect-src 'self';" in r.headers["content-security-policy"]


def test_an_app_page_is_never_sniffed_or_cached_stale(api):
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-cache"
    assert r.headers["referrer-policy"] == "no-referrer"
    etag = r.headers["etag"]
    again = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html",
                headers={"if-none-match": etag})
    assert again.status_code == 304


# --- the app's own little store --------------------------------------------


def test_what_you_did_in_an_app_is_yours(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    mine, theirs = api.token(APP, OWNER), api.token(APP, OTHER)
    api.client.put(f"https://{APP_HOST}/t/{mine}/_echo/data/swiped", content="mine")
    api.client.put(f"https://{APP_HOST}/t/{theirs}/_echo/data/swiped", content="theirs")

    r = api.client.get(f"https://{APP_HOST}/t/{mine}/_echo/data/swiped")
    assert r.json()["value"] == "mine"
    r = api.client.get(f"https://{APP_HOST}/t/{theirs}/_echo/data/swiped")
    assert r.json()["value"] == "theirs"


def test_shared_scope_is_the_one_both_viewers_see(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    mine, theirs = api.token(APP, OWNER), api.token(APP, OTHER)
    api.client.put(f"https://{APP_HOST}/t/{mine}/_echo/data/note?scope=shared",
                   content="agreed")
    r = api.client.get(f"https://{APP_HOST}/t/{theirs}/_echo/data/note?scope=shared")
    assert r.json()["value"] == "agreed"
    # ...and it did not leak into either viewer's own scope.
    assert api.client.get(
        f"https://{APP_HOST}/t/{theirs}/_echo/data/note").status_code == 404


def test_data_needs_a_token_for_this_app_too(api):
    tok = api.token(OTHER_APP, OWNER)
    assert api.client.get(
        f"https://{APP_HOST}/t/{tok}/_echo/data/anything").status_code == 404


def test_whoami_tells_the_app_who_is_holding_it(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    r = api.client.get(f"https://{APP_HOST}/t/{api.token(APP, OTHER)}/_echo/me")
    assert r.status_code == 200
    body = r.json()
    assert body["viewer"] == OTHER and body["slug"] == APP
    assert body["can_manage"] is False


def test_a_file_cannot_shadow_the_data_api(api):
    with pytest.raises(ValueError):
        api.ui.put_file(APP, "_echo/data/swiped", b"{}", actor=OWNER)


# --- storage caps: the blast radius ----------------------------------------


@pytest.mark.parametrize("bad", [
    "../../etc/passwd", "/etc/passwd", "a/../../b.html", ".env",
    "app.php", "run.sh", "deep/a/b/c/d/e/f/g.html", "", "x" * 200 + ".html",
])
def test_paths_that_are_refused_rather_than_sanitised(api, bad):
    with pytest.raises(ValueError):
        api.ui.normalize_path(bad)


def test_a_traversal_in_a_request_path_reads_nothing(api):
    tok = api.token(APP, OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/../../etc/passwd").status_code == 404


def test_only_the_owner_may_change_what_an_app_shows(api):
    with pytest.raises(PermissionError):
        api.ui.put_file(APP, "index.html", b"<h1>mine now</h1>", actor=STRANGER)
    api.apps.share_app(APP, OTHER, actor=OWNER)
    with pytest.raises(PermissionError):
        api.ui.put_file(APP, "index.html", b"<h1>mine now</h1>", actor=OTHER)
    r = api.as_user(OTHER).put(f"/api/apps/{APP}/ui/files/index.html",
                               content=b"<h1>mine now</h1>")
    assert r.status_code == 403
    assert api.ui.get_file(APP, "index.html")["content"] == PAGE


def test_an_oversized_file_is_refused_by_the_storage_layer(api):
    with pytest.raises(ValueError):
        api.ui.put_file(APP, "big.js", b"x" * (api.ui.MAX_FILE_BYTES + 1),
                        actor=OWNER)


def test_an_oversized_body_is_refused_before_it_is_read(api):
    r = api.as_user(OWNER).put(
        f"/api/apps/{APP}/ui/files/big.js",
        content=b"x" * 16, headers={"content-length": str(50 * 1024 * 1024)})
    assert r.status_code == 413


# --- editing an app in place -----------------------------------------------


def test_an_update_is_live_on_the_next_request(api):
    tok = api.token(APP, OWNER)
    assert _page(_on(api, APP_HOST, f"/t/{tok}/index.html")) == PAGE
    api.as_user(OWNER).put(f"/api/apps/{APP}/ui/files/index.html",
                           content=b"<h1>v2</h1>")
    assert _page(_on(api, APP_HOST, f"/t/{tok}/index.html")) == b"<h1>v2</h1>"


def test_a_restore_is_another_release_not_a_rewrite(api):
    first = api.ui.ui_summary(APP)["version"]
    api.ui.put_file(APP, "index.html", b"<h1>v2</h1>", actor=OWNER)
    api.as_user(OWNER).post(f"/api/apps/{APP}/ui/restore", json={"version": first})
    assert api.ui.get_file(APP, "index.html")["content"] == PAGE
    versions = [v["version"] for v in api.ui.list_versions(APP)]
    assert max(versions) > first + 1          # forward-only
    assert first in versions                  # and the old release is still logged


def test_the_manifest_says_whether_it_can_be_opened_and_by_whom(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    r = api.as_user(OTHER).get(f"/api/apps/{APP}/ui")
    assert r.status_code == 200
    body = r.json()
    assert body["entry"] == "index.html"
    assert body["host"] == APP_HOST
    assert body["can_manage"] is False
    assert [f["path"] for f in body["files"]] == ["index.html"]
    assert api.as_user(STRANGER).get(f"/api/apps/{APP}/ui").status_code == 404


def test_the_launch_url_is_minted_for_the_person_asking(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    r = api.as_user(OTHER).post(f"/api/apps/{APP}/ui/token")
    assert r.status_code == 200
    url = r.json()["url"]
    assert url.startswith(f"https://{APP_HOST}/t/")
    assert api.routes.read_token(url.split("/t/")[1].split("/")[0]) == (APP, OTHER)
    assert api.as_user(STRANGER).post(f"/api/apps/{APP}/ui/token").status_code == 404


def test_the_launch_carries_a_card_url_only_when_the_record_names_a_card_page(api):
    """Home's widget frames dashboard.path instead of index.html (Alex:
    the Tracker portal squeezed whole into a tile). Same token,
    same origin, only the path differs; no path, no card_url at all."""
    r = api.as_user(OWNER).post(f"/api/apps/{APP}/ui/token").json()
    assert "card_url" not in r
    api.apps.update_app(APP, {"dashboard": {"mode": "widget", "path": "card.html"}}, actor=OWNER)
    r = api.as_user(OWNER).post(f"/api/apps/{APP}/ui/token").json()
    assert r["card_url"].endswith("/card.html")
    assert r["card_url"].rsplit("/", 1)[0] + "/" == r["url"]


def test_the_card_url_reuses_the_launch_token_rather_than_minting_twice(api, monkeypatch):
    """itsdangerous stamps the signing second into the token, so two mints
    straddling a clock tick hand url and card_url DIFFERENT tokens (CI).
    The endpoint mints exactly once per request; the suffixing
    wrapper makes a second mint fail the prefix check deterministically
    instead of only on an unlucky second."""
    api.apps.update_app(APP, {"dashboard": {"mode": "widget", "path": "card.html"}}, actor=OWNER)
    real, mints = api.routes.mint_token, []

    def counting(slug, viewer):
        mints.append(slug)
        return f"{real(slug, viewer)}.m{len(mints)}"

    monkeypatch.setattr(api.routes, "mint_token", counting)
    r = api.as_user(OWNER).post(f"/api/apps/{APP}/ui/token").json()
    assert mints == [APP]
    assert r["card_url"].rsplit("/", 1)[0] + "/" == r["url"]


def test_a_card_path_cannot_leave_the_apps_own_ui(api):
    import pytest as _pt
    for bad in ("/etc/passwd", "../other", "a/../b", "https://evil.test/x", "card.html?x=1", "", "a b"):
        with _pt.raises(ValueError):
            api.apps.update_app(APP, {"dashboard": {"mode": "widget", "path": bad}}, actor=OWNER)
    assert api.apps.valid_card_path("cards/kpi.html")
    assert not api.apps.valid_card_path("javascript:alert(1)")


def test_an_app_with_no_page_offers_no_launch(api):
    r = api.as_user(OWNER).post(f"/api/apps/{OTHER_APP}/ui/token")
    assert r.status_code == 404
    assert r.json()["error"] == "no_ui"


def test_the_routes_are_mounted(api):
    from .route_paths import mounted_paths
    paths = mounted_paths(create_app())
    assert "/api/apps/{slug}/ui" in paths
    assert "/api/apps/{slug}/ui/token" in paths
    assert "/api/apps/{slug}/ui/files/{path:path}" in paths
    assert "/t/{token}/{path:path}" in paths


def test_the_cookie_strip_sits_outside_the_session_in_the_REAL_stack(api):
    """Ordering, not behaviour — the other cookie test builds its own app.

    AppHostMiddleware can only take the Cookie header away before a session
    is built from it if it runs OUTSIDE SessionMiddleware, and "outside" is
    decided by the order create_app() adds them (Starlette runs the LAST
    added first). That is an ordering nothing in the routes expresses, so a
    future middleware added in the wrong place would quietly hand an app
    host a live session instead of failing a test. This is that test.
    """
    names = [m.cls.__name__ for m in create_app().user_middleware]
    assert "AppHostMiddleware" in names, names
    assert "SessionMiddleware" in names, names
    assert names.index("AppHostMiddleware") < names.index("SessionMiddleware"), (
        "AppHostMiddleware must be added AFTER SessionMiddleware in "
        "create_app() so it ends up outside it: " + repr(names)
    )


# --- a signed-out person gets a sign-in page, never a broken one -----------
#
# A viewer with no Neo session must not get an app page rendered with no CSS
# and no JS; a signed-out person is sent to sign-in. A 404 is the right answer
# for a subresource, but a navigation is a human.

NAV = {"sec-fetch-dest": "document", "accept": "text/html"}


def _loc(r):
    return r.headers.get("location") or ""


def test_a_person_navigating_to_an_app_host_is_sent_to_sign_in(api):
    r = _on(api, APP_HOST, "/", headers=NAV, follow_redirects=False)
    assert r.status_code == 302, r.status_code
    assert "/login?next=" in _loc(r), _loc(r)
    assert f"/app/apps/{APP}" in _loc(r), _loc(r)


def test_an_expired_token_sends_the_person_to_sign_in_not_to_a_404(api, monkeypatch):
    tok = api.token(APP, OWNER)
    monkeypatch.setattr(api.routes, "TOKEN_MAX_AGE", -1)
    r = _on(api, APP_HOST, f"/t/{tok}/index.html", headers=NAV,
            follow_redirects=False)
    assert r.status_code == 302, r.status_code
    assert f"/app/apps/{APP}" in _loc(r), _loc(r)


def test_a_subresource_still_gets_the_bare_404(api, monkeypatch):
    """A redirect here would feed a login page to a <script> tag."""
    tok = api.token(APP, OWNER)
    monkeypatch.setattr(api.routes, "TOKEN_MAX_AGE", -1)
    for dest in ("script", "style", "image", "empty"):
        r = _on(api, APP_HOST, f"/t/{tok}/app.js",
                headers={"sec-fetch-dest": dest, "accept": "*/*"},
                follow_redirects=False)
        assert r.status_code == 404, (dest, r.status_code)


def test_the_redirect_tells_a_stranger_nothing_about_which_apps_exist(api):
    """Every slug-shaped host redirects - real app or not - so the existence
    answer stays behind the login rather than leaking in the status code."""
    real = _on(api, APP_HOST, "/", headers=NAV, follow_redirects=False)
    fake = _on(api, "no-such-app.apps.echo.test", "/",
               headers=NAV, follow_redirects=False)
    assert real.status_code == fake.status_code == 302


def test_signing_in_when_already_signed_in_goes_straight_through(api, monkeypatch):
    """Otherwise the redirect above dead-ends a person who IS signed in: their
    Neo session is fine, it was only the app token that expired."""
    import neo.web.routes.auth as auth_routes
    monkeypatch.setattr(auth_routes, "_user_from_session",
                        lambda req: {"email": OWNER})
    r = api.client.get(f"https://{ECHO_HOST}/login?next=/app/apps/{APP}",
                       follow_redirects=False)
    assert r.status_code == 302, r.status_code
    assert _loc(r) == f"/app/apps/{APP}", _loc(r)


# --- /_echo/authz: the subrequest a SERVICE app's nginx asks on every hit ---
#
# Proven end-to-end against a private nginx (7 steps, 11
# assertions). These pin the half that lives in this repo: the ANSWER. The
# nginx side is config, and `tools/neo-app-service.nginx.conf.example` holds
# the exact block that was proven against this endpoint.

def test_authz_hands_nginx_an_identity_the_client_cannot_forge(api):
    tok = api.token(APP, OWNER)
    r = _on(api, APP_HOST, f"/t/{tok}/_echo/authz",
            headers={"X-Echo-Viewer": "attacker@evil.example",
                     "X-Echo-Can-Manage": "1", "X-Echo-Slug": "other_app"})
    assert r.status_code == 200
    # The answer is derived from the signed token, never echoed from the request.
    assert r.headers["X-Echo-Viewer"] == OWNER
    assert r.headers["X-Echo-Slug"] == APP
    assert r.headers["X-Echo-Can-Manage"] == "1"


def test_authz_says_no_with_401_because_a_302_would_become_a_500(api):
    """nginx auth_request takes 2xx, passes 401/403, and makes a 500 of the
    rest. A redirect here would turn an expired token into a server error, so
    the sign-in redirect belongs in nginx's error_page, not in this answer."""
    tok = api.token(APP, STRANGER)
    r = _on(api, APP_HOST, f"/t/{tok}/_echo/authz",
            headers={"Accept": "text/html", "Sec-Fetch-Dest": "document"})
    assert r.status_code == 401
    assert "location" not in {k.lower() for k in r.headers}


def test_authz_is_re_asked_every_time_so_a_revoked_share_stops_the_next_hit(api):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    tok = api.token(APP, OTHER)
    assert _on(api, APP_HOST, f"/t/{tok}/_echo/authz").status_code == 200
    api.apps.revoke_share(APP, OTHER, actor=OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/_echo/authz").status_code == 401


def test_authz_refuses_an_identity_that_would_not_be_safe_in_a_header(api,
                                                                     monkeypatch):
    """A newline in a header value is a second header. The viewer comes out of
    a signature we minted, so this cannot happen today — which is exactly when
    it is cheap to make sure it stays that way."""
    tok = api.token(APP, OWNER)
    monkeypatch.setattr(api.routes, "_authorized",
                        lambda req, t: (APP, "a@b.com\r\nX-Admin: 1", {}))
    assert _on(api, APP_HOST, f"/t/{tok}/_echo/authz").status_code == 401


def test_authz_on_echos_own_host_is_refused_like_every_other_token_path(api):
    tok = api.token(APP, OWNER)
    assert api.client.get(f"https://{ECHO_HOST}/t/{tok}/_echo/authz").status_code == 404


# --- the one binary a service app may ship, and may never serve ------------
#
# better-sqlite3 is a native addon (``better_sqlite3.node``, 2.2 MB). Tracker
# needs it in its release tree; nothing needs it on the wire. Alex picked
# this over shipping a whole userland image: allow the extension
# for ``service`` records only, and never serve it.

NODE_SVC = "node_svc"
NODE_SVC_HOST = "node-svc.apps.echo.test"
ADDON = b"\x7fELF\x02\x01\x01" + b"not really an addon" * 8


def _node_service(api):
    api.apps.add_app({"slug": NODE_SVC, "display_name": "Node Svc",
                      "kind": "service", "identity_mode": "org",
                      "start_command": "node server.mjs",
                      "health_path": "/healthz", "db": "sqlite"},
                     created_by=OWNER)


def test_a_service_app_may_ship_a_native_addon(api):
    _node_service(api)
    out = api.ui.put_file(NODE_SVC, "better_sqlite3.node", ADDON, actor=OWNER)
    assert out["path"] == "better_sqlite3.node"
    assert api.ui.get_file(NODE_SVC, "better_sqlite3.node")["content"] == ADDON


def test_a_page_app_may_not_ship_a_native_addon(api):
    with pytest.raises(ValueError) as e:
        api.ui.put_file(APP, "better_sqlite3.node", ADDON, actor=OWNER)
    # The reason, not just a refusal: an author who reads "allowed: .css,
    # .html, …" learns nothing about why their own service app can do it.
    assert "service" in str(e.value)


def test_a_native_addon_is_never_served_over_http(api):
    """The whole point of option 1. It is in the bundle AND unreachable."""
    _node_service(api)
    api.ui.put_file(NODE_SVC, "better_sqlite3.node", ADDON, actor=OWNER)
    api.ui.put_file(NODE_SVC, "index.html", PAGE, actor=OWNER)
    tok = api.token(NODE_SVC, OWNER)
    r = _on(api, NODE_SVC_HOST, f"/t/{tok}/better_sqlite3.node")
    assert r.status_code == 404
    assert ADDON not in r.content
    # ...and the refusal is about the file, not about the app or the viewer:
    # the same token still opens the page next to it.
    assert _on(api, NODE_SVC_HOST, f"/t/{tok}/index.html").status_code == 200


def test_a_native_addon_in_a_subfolder_is_refused_too(api):
    _node_service(api)
    api.ui.put_file(NODE_SVC, "build/Release/better_sqlite3.node", ADDON,
                    actor=OWNER)
    tok = api.token(NODE_SVC, OWNER)
    r = _on(api, NODE_SVC_HOST, f"/t/{tok}/build/Release/better_sqlite3.node")
    assert r.status_code == 404


@pytest.mark.parametrize("bad", ["evil.so", "evil.exe", "run.sh", "x.dylib",
                                 "x.wasm", "x.bin"])
def test_service_kind_widens_the_allowlist_by_exactly_one_extension(api, bad):
    """``service`` is not an escape hatch for arbitrary binaries."""
    _node_service(api)
    with pytest.raises(ValueError):
        api.ui.put_file(NODE_SVC, bad, b"x" * 32, actor=OWNER)


def test_the_servable_set_and_the_storable_set_are_not_the_same_set(api):
    assert ".node" not in api.ui.CONTENT_TYPES
    assert ".node" in api.ui.ALL_FILE_TYPES
    assert api.ui.servable_over_http("index.html") is True
    assert api.ui.servable_over_http("better_sqlite3.node") is False
    assert api.ui.types_for_kind("app") == api.ui.CONTENT_TYPES
    assert ".node" in api.ui.types_for_kind("service")
    # A lookup (kind=None) resolves a stored path whatever its extension, so
    # an app whose kind changed can still read and delete what it wrote.
    assert api.ui.normalize_path("better_sqlite3.node") == "better_sqlite3.node"


def test_an_addon_can_be_read_back_and_deleted(api):
    """``get_file``/``delete_file`` resolve a stored name without loading the
    record. If the extension gate applied there too, a file this very module
    admitted would be unreadable and undeletable."""
    _node_service(api)
    api.ui.put_file(NODE_SVC, "better_sqlite3.node", ADDON, actor=OWNER)
    assert api.ui.get_file(NODE_SVC, "better_sqlite3.node")["content"] == ADDON
    assert api.ui.delete_file(NODE_SVC, "better_sqlite3.node", actor=OWNER)
    assert api.ui.get_file(NODE_SVC, "better_sqlite3.node") is None


def test_the_kind_is_what_makes_this_safe_and_it_cannot_be_flipped(api):
    """Widening by kind only holds if kind is immutable — otherwise a page
    app ships an addon by registering as a service and changing its mind."""
    _node_service(api)
    with pytest.raises(ValueError, match="kind can't change"):
        api.apps.update_app(NODE_SVC, {"kind": "app"}, actor=OWNER)


# --- archiving RETIRES the surface, it does not merely hide the record ------
#
# Dropping a record off the Apps gallery is not enough: an archived app that
# ships a UI must not keep serving it (and its own login) at its own hostname
# beside its replacement. These pin the stronger
# meaning: an archived app answers nothing, and unarchiving brings it back.


def test_an_archived_app_stops_serving_its_own_ui(api):
    tok = api.token(APP, OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code == 200

    api.apps.set_archived(APP, True, actor=OWNER)

    r = _on(api, APP_HOST, f"/t/{tok}/index.html")
    assert r.status_code in (401, 404), r.status_code
    assert PAGE not in r.content


def test_a_token_minted_before_archiving_does_not_outlive_it(api):
    """The token is a capability, never the authorization — the archived
    question is re-asked per request, like the share question already was."""
    tok = api.token(APP, OWNER)
    api.apps.set_archived(APP, True, actor=OWNER)
    for path in ("", "/", "/index.html", f"/{api.routes._RESERVED}/me"):
        r = _on(api, APP_HOST, f"/t/{tok}{path}")
        assert r.status_code in (401, 404), (path, r.status_code)


def test_unarchiving_brings_the_app_straight_back(api):
    tok = api.token(APP, OWNER)
    api.apps.set_archived(APP, True, actor=OWNER)
    assert _on(api, APP_HOST, f"/t/{tok}/index.html").status_code in (401, 404)

    api.apps.set_archived(APP, False, actor=OWNER)

    r = _on(api, APP_HOST, f"/t/{tok}/index.html")
    assert r.status_code == 200 and PAGE in r.content


def test_an_archived_apps_dashboard_card_stops_rendering(api):
    """The card is the other way an archived app stayed on screen: Alex's
    home layout still pointed at one, so it kept drawing its own login."""
    api.ui.data_put(APP, "card", json.dumps({"value": 42}),
                    scope="user", viewer=OWNER)
    before = api.as_user(OWNER).get(f"/api/apps/{APP}/card")
    assert before.status_code == 200

    api.apps.set_archived(APP, True, actor=OWNER)

    r = api.as_user(OWNER).get(f"/api/apps/{APP}/card")
    assert r.status_code == 404, r.status_code


# --- the card snapshot: Home paints a widget card from its last view --------


def test_an_html_page_carries_the_snapshot_script_aimed_only_at_echo(api):
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    tags = _SNAP_TAG.findall(r.content)
    assert len(tags) == 1
    # Posts to Neo's origin, never "*" (that would hand the view to any framer).
    assert f'"https://{ECHO_HOST}"'.encode() in tags[0]
    assert b"postMessage(m,T[i])" in tags[0] and tags[0].count(b"postMessage(") == 1
    assert b"window.parent===window" in tags[0]   # inert when not framed


def test_the_injected_script_reports_the_pages_height_only_to_echo(api):
    """Home sizes an app card to its content: the frame
    says how tall it is, through the SAME single post() aimed at Neo's
    origins, never "*" and never a second postMessage of its own."""
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    tag = _SNAP_TAG.findall(r.content)[0]
    assert b"post({type:'neo:card-height'" in tag
    assert b"ResizeObserver" in tag
    # A number and the frame's own viewport height (Home's loop guard), no DOM.
    assert re.search(rb"post\(\{type:'neo:card-height',v:\d+,h:h,vh:[^}]*\}\)", tag)
    assert b'var T=["https://' + ECHO_HOST.encode() + b'"]' in tag   # Neo only


def test_the_snapshot_script_runs_before_the_apps_own_scripts(api):
    api.ui.put_file(APP, "s.html",
                    b"<html><head><script>app()</script></head><body></body></html>",
                    actor=OWNER)
    body = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/s.html").content
    assert body.index(b"data-neo-snapshot") < body.index(b"app()")


def test_non_html_files_are_served_byte_for_byte(api):
    api.ui.put_file(APP, "app.js", b"console.log(1)", actor=OWNER)
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/app.js")
    assert r.content == b"console.log(1)"
    assert "-s" not in r.headers["etag"]


def test_a_new_snapshot_script_does_not_304_to_the_old_page(api):
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    sha_only = '"' + str(api.ui.get_file(APP, "index.html")["sha256"])[:32] + '"'
    assert r.headers["etag"] != sha_only
    again = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html",
                headers={"if-none-match": sha_only})
    assert again.status_code == 200


def test_no_echo_origin_means_no_snapshot_script(api, monkeypatch):
    monkeypatch.setattr(api.routes, "main_origin", lambda: "")
    monkeypatch.setattr(api.routes, "main_origins", lambda: [])
    r = _on(api, APP_HOST, f"/t/{api.token(APP, OWNER)}/index.html")
    assert r.content == PAGE


def test_public_origin_aliases_setting_is_validated():
    from neo.core import org_config
    with pytest.raises(org_config.OrgConfigError):
        org_config.coerce("public_origin_aliases", "neo.test")
    assert org_config.coerce(
        "public_origin_aliases", " https://Neo.test/ ,https://b.test") == "https://neo.test,https://b.test"


# --- the cost of one authz answer (slow_diag4) -------------------
#
# A trackpad scroll over a service app's page sent 305
# proxied requests in a minute, each one an nginx auth_request to
# /_echo/authz, and each authz answer opened 11-13 SQLite connections. These
# pin the fix: one connection per answer (two when the app has a group share,
# the group lookup living in org_groups), the same allow/deny on the very next
# request, and a thread budget of its own so a storm cannot starve /healthz.

def _count_connects(api, monkeypatch):
    calls = []
    real = api.apps._db_connect

    def counting(*a, **kw):
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(api.apps, "_db_connect", counting)
    return calls


def _authz(api, tok):
    return _on(api, APP_HOST, f"/t/{tok}/_echo/authz")


def test_an_authz_answer_for_the_owner_is_one_db_connection(api, monkeypatch):
    tok = api.token(APP, OWNER)
    assert _authz(api, tok).status_code == 200          # warm schema memo etc.
    calls = _count_connects(api, monkeypatch)
    r = _authz(api, tok)
    assert r.status_code == 200
    assert r.headers["X-Echo-Can-Manage"] == "1"
    assert len(calls) <= 1, f"{len(calls)} connections for one authz answer"


def test_an_authz_answer_for_a_shared_viewer_is_one_db_connection(api, monkeypatch):
    api.apps.share_app(APP, OTHER, actor=OWNER)
    tok = api.token(APP, OTHER)
    assert _authz(api, tok).status_code == 200
    calls = _count_connects(api, monkeypatch)
    r = _authz(api, tok)
    assert r.status_code == 200
    assert r.headers["X-Echo-Can-Manage"] == "0"
    assert len(calls) <= 1, f"{len(calls)} connections for one authz answer"
    # A refusal costs the same one connection, not more.
    calls.clear()
    assert _authz(api, api.token(APP, STRANGER)).status_code == 401
    assert len(calls) <= 1, f"{len(calls)} connections for one refusal"


def test_a_group_share_adds_exactly_the_group_lookup(api, monkeypatch):
    from neo.core import org_groups
    admin = "ada@example.com"
    _seed_user(api.apps, admin, "admin")
    g = org_groups.create_group("Ops Crew", actor=admin)
    org_groups.add_member(int(g["id"]), OTHER, actor=admin)
    api.apps.share_app_group(APP, int(g["id"]), actor=OWNER)
    tok = api.token(APP, OTHER)
    assert _authz(api, tok).status_code == 200
    calls = _count_connects(api, monkeypatch)
    assert _authz(api, tok).status_code == 200
    assert len(calls) <= 2, f"{len(calls)} connections with a group share"
    # Leaving the group is effective on the very next request.
    org_groups.remove_member(int(g["id"]), OTHER, actor=admin)
    assert _authz(api, tok).status_code == 401


def test_authz_archive_and_sign_out_land_on_the_very_next_request(api):
    tok = api.token(APP, OWNER)
    assert _authz(api, tok).status_code == 200
    api.apps.set_archived(APP, True, actor=OWNER)
    assert _authz(api, tok).status_code == 401
    api.apps.set_archived(APP, False, actor=OWNER)
    assert _authz(api, tok).status_code == 200

    api.apps.share_app(APP, OTHER, actor=OWNER)
    tok2 = api.token(APP, OTHER)
    assert _authz(api, tok2).status_code == 200
    api.apps.revoke_share(APP, OTHER, actor=OWNER)
    assert _authz(api, tok2).status_code == 401

    time.sleep(1.05)          # the cutoff has whole-second resolution
    api.apps.revoke_app_tokens(OWNER)
    assert _authz(api, tok).status_code == 401


def test_authz_can_manage_is_the_same_rule_as_can_manage(api):
    co, boss = "cora@example.com", "sam@example.com"
    _seed_user(api.apps, co, "member")
    _seed_user(api.apps, boss, "super_admin")
    api.apps.add_owner(APP, co, actor=OWNER)
    for viewer, want in ((OWNER, "1"), (co, "1"), (boss, "1")):
        r = _authz(api, api.token(APP, viewer))
        assert r.status_code == 200, viewer
        assert r.headers["X-Echo-Can-Manage"] == want, viewer
        assert api.apps.can_manage(APP, viewer) is True
    api.apps.share_app(APP, OTHER, actor=OWNER)
    r = _authz(api, api.token(APP, OTHER))
    assert r.headers["X-Echo-Can-Manage"] == "0"
    assert api.apps.can_manage(APP, OTHER) is False


def test_authz_facts_agree_with_the_per_helper_answers(api):
    """The one-connection facts are the same answers the helpers give."""
    api.apps.share_app(APP, OTHER, actor=OWNER)
    for viewer in (OWNER, OTHER, STRANGER, ""):
        f = api.apps.authz_facts(APP, viewer)
        assert f["spec"] == api.apps.get_spec(APP)
        assert f["archived"] == api.apps.is_archived(APP)
        assert f["revoked_at"] == api.apps.app_tokens_revoked_at(viewer)
        assert f["role"] == api.apps._role_of(viewer)
        assert api.apps.facts_can_view(f, viewer) == api.apps.can_view(APP, viewer)
        assert api.apps.facts_can_manage(f, viewer) == api.apps.can_manage(APP, viewer)
    assert api.apps.authz_facts("no_such_app", OWNER) is None


def test_an_authz_storm_has_its_own_threads_and_cannot_starve_healthz(api, monkeypatch):
    """20 slow authz answers in flight at once: at most 8 run (their own
    limiter), and /healthz still answers promptly from the shared pool."""
    import asyncio
    import threading
    import httpx

    gate = threading.Event()
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    real = api.apps.authz_facts

    def slow_facts(slug, viewer, *a, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        try:
            gate.wait(10)
            return real(slug, viewer, *a, **kw)
        finally:
            with lock:
                state["now"] -= 1

    monkeypatch.setattr(api.apps, "authz_facts", slow_facts)
    tok = api.token(APP, OWNER)
    app = api.client.app

    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport) as c:
            storm = [asyncio.create_task(
                c.get(f"https://{APP_HOST}/t/{tok}/_echo/authz"))
                for _ in range(20)]
            try:
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    if state["now"] >= 8:
                        break
                await asyncio.sleep(0.2)
                t0 = time.monotonic()
                h = await c.get(f"https://{ECHO_HOST}/healthz")
                took = time.monotonic() - t0
            finally:
                gate.set()
            rs = await asyncio.gather(*storm)
            return h, took, rs

    h, took, rs = asyncio.run(main())
    assert state["peak"] <= 8, f"{state['peak']} authz answers ran at once"
    assert state["peak"] >= 2      # they did run concurrently, not serially
    assert h.status_code in (200, 503)
    assert took < 5.0, f"/healthz took {took:.2f}s behind the authz storm"
    assert all(r.status_code == 200 for r in rs)


def test_a_slow_save_does_not_reach_the_next_owner_of_the_name(api):
    """The app changes hands while the body is still arriving."""
    import asyncio
    from types import SimpleNamespace as NS
    tok = api.token(APP, OWNER)

    async def body():
        api.apps.remove_app(APP, actor=OWNER)
        api.apps.add_app(dict(SPEC), created_by=OTHER)
        return b"PLANTED"
    r = asyncio.run(api.routes.app_data(tok, "notes", NS(
        method="PUT", headers={"host": APP_HOST}, cookies={}, query_params={"scope": "shared"},
        state=NS(), session={}, body=body, url=NS(path="/"), client=None)))
    assert r.status_code == 404
    assert api.ui.data_get(APP, "notes", scope="shared", viewer=OTHER) is None
