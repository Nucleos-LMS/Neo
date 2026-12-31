"""Org static sites moved to runtime apps: the data-driven 301 and public apps.

An org's own static sites used to be committed under the web app's ``static/`` and
were public at ``/static/<dir>/``. They are runtime apps now. What this file
pins:

* NEUTRAL DEFAULTS. With the org keys unset there is no redirect (an old path
  is the static mount's plain 404) and no app answers without a token.
* ``legacy_static_redirects`` is data: longest prefix wins, a slug or an
  https URL are the only targets (never an open redirect), and a path the tree
  still serves is never redirected.
* ``apps_public`` publishes a kind="app" record on its own host without a
  token. A private app stays refused; an archived one is refused; an overflow
  app only splices in when it has the same owner.
* The signed-out landing page names no org unless the org's data does.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

pytestmark = pytest.mark.usefixtures("settings_there")

OWNER = "owner@example.org"
OTHER = "other@example.org"
HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"

SITE = "org_site"
SITE_HOST = "org-site.apps.echo.test"
MEDIA = "org_site_media1"
FOREIGN = "someone_elses"
PRIVATE = "private_tool"
PRIVATE_HOST = "private-tool.apps.echo.test"

PAGE = b"<!doctype html><title>Org site</title><img src='img/a.png'>"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _spec(slug, **kw):
    return {"slug": slug, "display_name": slug, "kind": "app",
            "identity_mode": "personal", "category": "Website", **kw}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "legacy.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-legacy-static")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)
    import neo.web.routes.legacy_static as legacy
    importlib.reload(legacy)
    from neo.core import org_config
    org_config._clear_cache()

    org_apps.add_app(_spec(SITE, egress_domains=["youtube.com"]), created_by=OWNER)
    org_apps.add_app(_spec(MEDIA), created_by=OWNER)
    org_apps.add_app(_spec(FOREIGN), created_by=OTHER)
    org_apps.add_app(_spec(PRIVATE), created_by=OWNER)
    app_ui_mod.put_file(SITE, "index.html", PAGE, actor=OWNER)
    app_ui_mod.put_file(SITE, "about.html", b"<title>About</title>", actor=OWNER)
    app_ui_mod.put_file(MEDIA, "img/a.png", PNG, actor=OWNER)
    app_ui_mod.put_file(FOREIGN, "img/b.png", PNG, actor=OTHER)
    app_ui_mod.put_file(PRIVATE, "index.html", b"<title>secret</title>", actor=OWNER)

    def setkey(key, value):
        org_config.set(key, value if isinstance(value, str) else json.dumps(value),
                       by="test")

    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")
    return type("Env", (), {"c": client, "set": staticmethod(setkey),
                            "apps": org_apps, "legacy": legacy})


def _get(env, url, **kw):
    return env.c.get(url, follow_redirects=False, **kw)


# --- 1. neutral defaults -----------------------------------------------------


def test_unset_map_is_a_plain_404(env):
    r = _get(env, "/static/site-redesign/index.html")
    assert r.status_code == 404
    assert "location" not in r.headers


def test_unset_public_list_serves_nothing_without_a_token(env):
    r = _get(env, f"https://{SITE_HOST}/")
    assert r.status_code in (403, 404)
    assert b"Org site" not in r.content


# --- 2. the redirect map -----------------------------------------------------


def test_mapped_prefix_301s_to_the_app_launcher_when_private(env):
    env.set("legacy_static_redirects", {"/static/old-site/": SITE})
    r = _get(env, "/static/old-site/about.html")
    assert r.status_code == 301
    assert r.headers["location"] == f"https://{ECHO_HOST}/app/apps/{SITE}"


def test_mapped_prefix_301s_to_the_same_file_when_public(env):
    env.set("legacy_static_redirects", {"/static/old-site/": SITE})
    env.set("apps_public", {SITE: []})
    r = _get(env, "/static/old-site/about.html?x=1")
    assert r.status_code == 301
    assert r.headers["location"] == f"https://{SITE_HOST}/about.html?x=1"
    # The bare dir, with and without its slash.
    assert _get(env, "/static/old-site/").headers["location"] == f"https://{SITE_HOST}/"
    assert _get(env, "/static/old-site").headers["location"] == f"https://{SITE_HOST}/"


def test_longest_prefix_wins_and_renamed_files_map_inside_the_app(env):
    env.set("apps_public", {SITE: []})
    env.set("legacy_static_redirects", {
        "/static/old-site/": SITE,
        "/static/old-site/a-very-long-name.html": f"{SITE}/a-short-name.html",
    })
    r = _get(env, "/static/old-site/a-very-long-name.html")
    assert r.headers["location"] == f"https://{SITE_HOST}/a-short-name.html"
    r = _get(env, "/static/old-site/other.html")
    assert r.headers["location"] == f"https://{SITE_HOST}/other.html"


def test_https_target_is_allowed(env):
    env.set("legacy_static_redirects", {"/static/gone/": "https://example.org/new/"})
    r = _get(env, "/static/gone/x.html")
    assert r.status_code == 301
    assert r.headers["location"] == "https://example.org/new/x.html"


@pytest.mark.parametrize("target", ["http://evil.test/", "//evil.test/", "/elsewhere",
                                    "javascript:alert(1)"])
def test_never_an_open_redirect(env, target):
    env.set("legacy_static_redirects", {"/static/gone/": target})
    r = _get(env, "/static/gone/x.html")
    assert r.status_code == 404
    assert "location" not in r.headers


def test_a_path_the_tree_still_serves_is_never_redirected(env):
    env.set("legacy_static_redirects", {"/static/": "https://example.org/"})
    r = _get(env, "/static/manifest.json")
    assert r.status_code == 200


def test_bad_json_is_treated_as_unset(env):
    env.set("legacy_static_redirects", "{not json")
    assert _get(env, "/static/old-site/x").status_code == 404


def test_product_landing_old_url_moves_to_root(env):
    r = _get(env, "/static/echo-landing/")
    assert r.status_code == 301 and r.headers["location"] == "/"


# --- 3. public apps ----------------------------------------------------------


def test_listed_app_is_served_without_a_token(env):
    env.set("apps_public", {SITE: [MEDIA]})
    r = _get(env, f"https://{SITE_HOST}/")
    assert r.status_code == 200 and b"Org site" in r.content
    assert "set-cookie" not in r.headers
    csp = r.headers["content-security-policy"]
    assert "frame-src https://youtube.com https://www.youtube.com" in csp
    assert "connect-src 'self' https://youtube.com" in csp
    # An overflow file, same owner: served on the primary's origin.
    r = _get(env, f"https://{SITE_HOST}/img/a.png")
    assert r.status_code == 200 and r.content == PNG
    etag = r.headers["etag"]
    assert _get(env, f"https://{SITE_HOST}/img/a.png",
                headers={"If-None-Match": etag}).status_code == 304


def test_post_is_never_answered_publicly(env):
    env.set("apps_public", {SITE: []})
    r = env.c.post(f"https://{SITE_HOST}/index.html", content=b"x")
    assert r.status_code in (403, 404, 405)


def test_overflow_with_another_owner_is_not_spliced_in(env):
    env.set("apps_public", {SITE: [FOREIGN]})
    assert _get(env, f"https://{SITE_HOST}/img/b.png").status_code == 404


def test_unlisted_app_stays_private(env):
    env.set("apps_public", {SITE: []})
    r = _get(env, f"https://{PRIVATE_HOST}/")
    assert r.status_code in (403, 404)
    assert b"secret" not in r.content


def test_archived_app_is_not_served(env):
    env.set("apps_public", {SITE: []})
    env.apps.set_archived(SITE, True, actor=OWNER)
    r = _get(env, f"https://{SITE_HOST}/")
    assert r.status_code in (403, 404, 410)
    assert b"Org site" not in r.content


def test_non_app_kind_is_not_served(env, monkeypatch):
    env.set("apps_public", {SITE: []})
    real = env.apps.get_spec
    monkeypatch.setattr(env.apps, "get_spec",
                        lambda s, *a, **k: {**(real(s) or {}), "kind": "service"})
    r = _get(env, f"https://{SITE_HOST}/")
    assert b"Org site" not in r.content


def test_public_resolution_is_cached_but_archive_is_immediate(env, monkeypatch):
    env.set("apps_public", {SITE: [MEDIA]})
    calls = []
    real = env.apps.get_spec
    monkeypatch.setattr(env.apps, "get_spec",
                        lambda s, *a, **k: calls.append(s) or real(s, *a, **k))
    assert _get(env, f"https://{SITE_HOST}/").status_code == 200
    n = len(calls)
    assert n >= 1
    for _ in range(3):
        assert _get(env, f"https://{SITE_HOST}/img/a.png").status_code == 200
    assert len(calls) == n          # resolved once, not per asset
    # Editing the public list takes effect at once (the key changes).
    env.set("apps_public", {SITE: []})
    assert _get(env, f"https://{SITE_HOST}/img/a.png").status_code == 404
    # Archiving never waits on the cache.
    env.set("apps_public", {SITE: [MEDIA]})
    assert _get(env, f"https://{SITE_HOST}/").status_code == 200
    env.apps.set_archived(SITE, True, actor=OWNER)
    r = _get(env, f"https://{SITE_HOST}/")
    assert r.status_code in (403, 404, 410) and b"Org site" not in r.content


def test_signed_in_viewer_also_sees_overflow_files(env):
    env.set("apps_public", {SITE: [MEDIA]})
    from neo.web.routes import app_ui as ui_routes
    url = ui_routes.app_url(SITE, OWNER, "img/a.png")
    r = _get(env, url)
    assert r.status_code == 200 and r.content == PNG


# --- 4. the landing page is neutral --------------------------------------------


def test_landing_names_no_org_by_default(env):
    r = _get(env, "/")
    assert r.status_code == 200
    body = r.text
    assert "a  product" not in body
    assert "product</" not in body or "a " not in body.split("product</")[0][-4:]
    # The address of the public source is the one place the name may appear.
    assert "nucleos" not in body.replace("github.com/Nucleos-LMS/Neo", "").lower()


def test_landing_names_the_org_from_data(env):
    env.set("org_name", "Example Org")
    env.set("brand_org_logo_domain", "example.org")
    r = _get(env, "/")
    assert "a Example Org product" in r.text
    assert 'href="https://www.example.org"' in r.text


def test_landing_refuses_a_hostile_domain_value(env):
    env.set("org_name", "Example Org")
    env.set("brand_org_logo_domain", 'x.org" onmouseover="alert(1)')
    r = _get(env, "/")
    assert "onmouseover" not in r.text
