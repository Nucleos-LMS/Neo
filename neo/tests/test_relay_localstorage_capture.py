"""A portal session saved through the connect card must survive its first
server-side (headless) use.

Root cause of the bug: the capture path only ever read
``context.cookies()``. The portal's actual auth state (an ID token) lives
in localStorage, not a cookie — cookies were a secondary signal. So the save
wrote a session that LOOKED complete (three cookies, none expiring) but was
missing the one thing the site's own JS checks on load. The first navigation
clears ``portal_id_token`` and every later nav bounces to /sign-in.

Fix: capture + persist + replay ``context.storage_state()["origins"]``
(localStorage) alongside cookies, on the v2 (capture-all / runtime-app) path
that runtime app records use. v1 (hand-written COOKIE_SPECS) platforms are
untouched — none of them have ever needed this.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest



@pytest.fixture()
def sb(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "r2.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)  # a turn's requester must not leak in
    (tmp_path / "creds").mkdir(parents=True, exist_ok=True)
    from neo.domain import org_apps
    from neo.domain import social_browser
    importlib.reload(org_apps)
    importlib.reload(social_browser)
    social_browser.bump_runtime_platforms()
    return social_browser


@pytest.fixture()
def apps(sb):
    from neo.domain import org_apps
    return org_apps


def _record(apps, slug="portal", **over):
    spec = {
        "slug": slug,
        "display_name": "Acme Portal",
        "kind": "browser_session",
        "identity_mode": "org",
        "login_url": "https://portal.example/sign-in",
        "warm_url": "https://portal.example/home",
    }
    spec.update(over)
    apps.add_app(spec, created_by="alex@example.com")
    return spec


def _cookies(*names, domain=".portal.example"):
    return [{"name": n, "value": f"v-{n}", "domain": domain, "path": "/",
             "httpOnly": True, "secure": True} for n in names]


def _origins(*, origin="https://portal.example", items=None):
    return [{
        "origin": origin,
        "localStorage": items or [
            {"name": "firebase:authUser:portal-app", "value": '{"stsTokenManager":{}}'},
        ],
    }]


# --- save persists origins ---------------------------------------------------

def test_save_persists_localstorage_alongside_cookies(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies(
        "portal", _cookies("portal_id_token", "portal_second_factor"),
        logged_in_hint=True, origins=_origins(),
    )
    assert out["ok"], out
    path = sb._cookies_file_for("portal", None)
    blob = json.loads(path.read_text())
    assert blob["_v"] == 2
    assert blob["origins"], "localStorage must land in the saved blob, not just cookies"
    assert blob["origins"][0]["origin"] == "https://portal.example"


def test_omitting_origins_still_saves_cookies_only(sb, apps):
    """Callers that haven't been updated (or a non-Playwright save) must not
    break — origins is additive, not required."""
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("portal", _cookies("portal_id_token"),
                                  logged_in_hint=True)
    assert out["ok"], out
    path = sb._cookies_file_for("portal", None)
    blob = json.loads(path.read_text())
    assert blob["origins"] == []


def test_junk_origins_entries_are_dropped(sb, apps):
    """Only well-formed {origin, localStorage} entries are trusted — a
    malformed value must not corrupt the saved blob or crash the save."""
    _record(apps)
    sb.bump_runtime_platforms()
    bad = [{"origin": "https://portal.example"},  # missing localStorage
           {"localStorage": []},                 # missing origin
           "not even a dict",
           None]
    out = sb.save_session_cookies("portal", _cookies("portal_id_token"),
                                  logged_in_hint=True, origins=bad)
    assert out["ok"], out
    blob = json.loads(sb._cookies_file_for("portal", None).read_text())
    assert blob["origins"] == []


# --- load/replay passes origins through to Playwright ------------------------

def test_storage_state_passthrough_carries_origins(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    sb.save_session_cookies(
        "portal", _cookies("portal_id_token", "portal_second_factor",
                           "portal_trusted_browser"),
        logged_in_hint=True, origins=_origins(),
    )
    path = sb._cookies_file_for("portal", None)
    blob = json.loads(path.read_text())
    state = sb._storage_state_from_cookies("portal", blob)
    assert state["origins"] == blob["origins"]
    assert len(state["cookies"]) == 3


# A blank person is refused on the shared social session, so the
# load tests name one.
_PERSON = "member@org7.example"


def test_end_to_end_config_load_carries_origins_for_new_context(sb, apps, monkeypatch):
    """SocialBrowserConfig.load() is what gets handed straight to Playwright's
    browser.new_context(storage_state=...) on replay — if origins doesn't
    survive to here, the fix is cosmetic."""
    _record(apps)
    sb.bump_runtime_platforms()
    sb.save_session_cookies(
        "portal", _cookies("portal_id_token", "portal_second_factor",
                           "portal_trusted_browser"),
        logged_in_hint=True, origins=_origins(), user=_PERSON,
    )
    cfg = sb.SocialBrowserConfig.load("portal", user=_PERSON)
    assert cfg.storage_state is not None
    assert cfg.storage_state["origins"], (
        "a replayed session with no origins is exactly the bug: the site's "
        "JS reads localStorage on load, finds nothing, and clears auth"
    )
    assert cfg.storage_state["origins"][0]["origin"] == "https://portal.example"


def test_pre_fix_saved_session_still_loads_cookie_only(sb, apps):
    """Backward compat: a blob saved BEFORE this fix has no "origins" key at
    all. It must still load (degraded to cookies-only, exactly the pre-fix
    behavior) rather than raise."""
    _record(apps)
    sb.bump_runtime_platforms()
    path = sb._cookies_file_for("portal", _PERSON)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"_v": 2, "cookies": [
        {"name": "portal_id_token", "value": "v", "domain": ".portal.example",
         "path": "/", "httpOnly": True, "secure": True},
    ]}))
    cfg = sb.SocialBrowserConfig.load("portal", user=_PERSON)
    assert cfg.storage_state["origins"] == []
    assert len(cfg.storage_state["cookies"]) == 1


def test_v1_builtin_platforms_are_unaffected(sb):
    """The fix is scoped to v2/capture-all records. Hand-written COOKIE_SPECS
    platforms (every built-in) keep returning an empty origins list, same as
    before — none of them have ever carried localStorage."""
    state = sb._storage_state_from_cookies("linkedin", {"li_at": "abc"})
    assert state["origins"] == []
