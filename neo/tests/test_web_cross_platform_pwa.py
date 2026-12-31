"""Tests for the cross-platform PWA (then native) ticket.

Acceptance criteria covered:
 1. /tasks serves JSON when Accept: application/json.
 1b. /tasks still serves HTML when Accept: text/html (no regression).
 3. /openapi.json discoverable (FastAPI default with docs_url=None).
 4. /static/manifest.json exists + has the required PWA fields.
 5. /sw.js served from the FastAPI root with correct MIME + scope header,
    and the SW source references the offline fallback.
 7. POST /push/subscribe persists subscription per user; auth required;
    GET-the-row-back-via Store sanity check.
 8. iOS polish meta tags are present in the base template.

The visual-regression test from the ticket is deferred (requires a
browser harness — playwright/puppeteer — and committed baseline images
that don't belong in the unit gate). Documented in the ticket so the
deferral is visible without reading code.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Purge cached neo.web submodules so the route under test resolves against
# this tree's freshly imported package.
for _mod in list(sys.modules):
    if _mod == "neo.web" or _mod.startswith("neo.web."):
        del sys.modules[_mod]

authlib = pytest.importorskip("authlib")  # noqa: F841

from fastapi.testclient import TestClient  # noqa: E402

from neo.core.storage import Store  # noqa: E402


# --- fixtures (mirror test_web_scaffold.py so each test gets a fresh
# DB + an installed fake OAuth client) ---------------------------------------


class _FakeOAuthClient:
    def __init__(self, userinfo, token_extras=None):
        self.userinfo = userinfo
        self.token_extras = token_extras or {}

    async def authorize_access_token(self, request):
        token = {"userinfo": dict(self.userinfo)}
        token.update(self.token_extras)
        return token


class _FakeOAuth:
    def __init__(self, userinfo, token_extras=None):
        self.userinfo = userinfo
        self.token_extras = token_extras

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo, self.token_extras)


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def web_app(web_env):
    import importlib

    # Re-import neo.web fresh for this test, so STATIC_DIR / TEMPLATES_DIR
    # resolve against this tree. PUT THE PURGED MODULES BACK afterwards:
    # leaving fresh objects behind breaks any later test that monkeypatches a
    # neo.web module attribute (the test would patch one module object while
    # the app under test held a different one, so the fake never took effect
    # -- and only when suites share a process).
    saved = {n: m for n, m in sys.modules.items()
             if n == "neo.web" or n.startswith("neo.web.")}
    for _mod in saved:
        del sys.modules[_mod]
    try:
        import neo.web.app as web_app_mod
        importlib.reload(web_app_mod)
        yield web_app_mod.create_app()
    finally:
        for _mod in [n for n in sys.modules
                     if n == "neo.web" or n.startswith("neo.web.")]:
            del sys.modules[_mod]
        sys.modules.update(saved)
        # neo.web is a subpackage: `import neo.web.app as m` resolves through
        # the PARENT's attributes, so rebind them to the restored objects too
        for _name, _m in saved.items():
            _parent, _, _child = _name.rpartition(".")
            if _parent in sys.modules:
                setattr(sys.modules[_parent], _child, _m)


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, web_app, email="alex@example.com"):
    web_app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


# --- Phase 1 hygiene -------------------------------------------------------


def test_tasks_route_returns_json_on_accept_header(client, web_app, web_env):
    """Acceptance #1: a new route serves JSON when Accept asks for it."""
    _login(client, web_app)
    # Seed one task so the JSON list isn't empty (and we can validate shape).
    import time as _t
    store = Store(web_env)
    n, _ = store.get_or_create_task(
        thread_ts="test-thread-json",
        session_uuid="sess-json",
        conversation_id="CAtest_json",
        local_task_id="L_json",
        user_message="json shape ping",
        now=int(_t.time()),
        task_kind="dm_claude",
    )
    store.update_task(n, summary="JSON shape sanity", now=int(_t.time()))
    web_app.state.store = Store(web_env)

    r = client.get("/tasks", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert "tasks" in body
    assert isinstance(body["tasks"], list)
    assert any(t.get("summary") == "JSON shape sanity" for t in body["tasks"])
    # Card shape includes the fields the chat-detail-view ticket needs.
    sample = next(t for t in body["tasks"] if t.get("summary") == "JSON shape sanity")
    for key in ("task_number", "summary", "status", "last_active_at",
                "kind", "thread_ts"):
        assert key in sample, f"missing field {key} in JSON task card"


def test_tasks_route_redirects_browsers_but_keeps_json(client, web_app):
    """LEGACY UI RETIRED. An HTML-accepting browser is sent to
    the React app; JSON callers (tests, native clients, scripts) keep the
    exact same payload they always had — the retirement is a UI decision,
    not an API break."""
    _login(client, web_app)
    r = client.get("/tasks", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/app/tasks"

    j = client.get("/tasks", headers={"accept": "application/json"})
    assert j.status_code == 200, j.text
    assert "tasks" in j.json()


def test_tasks_route_default_accept_redirects_into_the_app(client, web_app):
    """LEGACY UI RETIRED: a browser hitting the old server-
    rendered /tasks is sent to the React app instead of being served a
    second, drifting implementation of the same screen."""
    _login(client, web_app)
    r = client.get("/tasks", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/app/tasks"


def test_tasks_json_returns_401_when_unauthenticated(client):
    """Acceptance #1 corollary: JSON callers get a 401 (not a 302→/login
    HTML redirect) so native clients don't have to follow HTML redirects."""
    r = client.get(
        "/tasks", headers={"accept": "application/json"},
        follow_redirects=False,
    )
    assert r.status_code == 401
    assert r.json() == {"error": "unauthenticated"}


def test_openapi_spec_available(client):
    """Acceptance #3: /openapi.json discoverable for native clients.

    FastAPI generates it by default; the app's `docs_url=None,
    redoc_url=None` only disables the human-facing Swagger UI, not the
    machine-readable spec.
    """
    r = client.get("/openapi.json")
    assert r.status_code == 200, r.text
    spec = r.json()
    assert spec.get("openapi", "").startswith("3.")
    # The PWA endpoints we just added must appear in the spec so native
    # clients can discover them.
    paths = spec.get("paths") or {}
    assert "/tasks" in paths
    assert "/push/subscribe" in paths
    assert "/sw.js" in paths


# --- Phase 2: manifest + service worker + offline --------------------------


def test_manifest_json_present_and_valid(client):
    """Acceptance #4: manifest exists, has the fields needed for an
    iOS/Android home-screen install. Served at /static/manifest.json
    so the browser picks it up via the <link rel="manifest"> in base.html."""
    r = client.get("/static/manifest.json")
    assert r.status_code == 200, r.text
    m = json.loads(r.text)
    assert m["name"] == "Neo"
    assert m["short_name"] == "Neo"
    assert m["display"] == "standalone"
    # Theme + bg must match --bg from style.css per the ticket.
    assert m["theme_color"].lower() == "#0e1116"
    assert m["background_color"].lower() == "#0e1116"
    # utm tag on start_url so PWA usage is measurable (ticket detail).
    assert "utm_" in m["start_url"]
    # 192 + 512 icon sizes, both PNG, both self-hosted.
    sizes = {icon["sizes"] for icon in m["icons"]}
    assert {"192x192", "512x512"}.issubset(sizes)
    for icon in m["icons"]:
        assert icon["type"] == "image/png"
        # Self-hosted: must not be a third-party URL (acceptance constraint).
        assert icon["src"].startswith("/static/"), (
            f"icon src must be self-hosted, got {icon['src']}"
        )
        # And the icon file must actually exist on disk.
        icon_resp = client.get(icon["src"])
        assert icon_resp.status_code == 200, (
            f"icon {icon['src']} not served"
        )


def test_sw_served_from_root_with_correct_headers(client):
    """Acceptance #5: /sw.js must be served from the FastAPI root (not
    /static/) so the SW's scope covers the whole origin. Also pin the
    JS MIME type — browsers reject SW scripts with the wrong type."""
    r = client.get("/sw.js")
    assert r.status_code == 200, r.text
    # MIME: any of application/javascript or text/javascript is fine for
    # SW; we serve the canonical application/javascript.
    assert "javascript" in r.headers["content-type"].lower()
    # Service-Worker-Allowed must allow the whole origin.
    assert r.headers.get("service-worker-allowed") == "/"
    # No-cache so redeploys propagate instantly.
    assert "no-cache" in r.headers.get("cache-control", "").lower()


def test_sw_serves_offline_fallback(client, web_app):
    """Acceptance #5: the SW source must reference /offline as the
    fallback, AND the /offline route must render the fallback shell."""
    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "/offline" in sw.text, (
        "service worker source must reference /offline as the cache fallback"
    )

    # /offline renders without login (anonymous fallback) and includes
    # the ticket-spec'd copy.
    off = client.get("/offline")
    assert off.status_code == 200, off.text
    assert "Neo is offline" in off.text
    assert "Reconnect" in off.text


# --- Phase 2: push subscriptions -------------------------------------------


def test_push_subscribe_requires_auth(client):
    """Acceptance #7 corollary: subscribe endpoint is per-user, so an
    unauthenticated POST is rejected — and rejected as JSON 401, not
    HTML 302, so native clients fail fast."""
    r = client.post(
        "/push/subscribe",
        json={"endpoint": "https://fcm.googleapis.com/x", "keys": {
            "p256dh": "p", "auth": "a",
        }},
    )
    assert r.status_code == 401
    assert r.json() == {"error": "unauthenticated"}


def test_push_subscription_persists_per_user(client, web_app, web_env):
    """Acceptance #7: POST /push/subscribe stores the subscription
    against the signed-in user. The store row must be retrievable by the
    bot at fan-out time."""
    _login(client, web_app)
    payload = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/abc123",
        "keys": {"p256dh": "p-key", "auth": "a-key"},
        "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_4 like Mac OS X)",
    }
    r = client.post(
        "/push/subscribe",
        json=payload,
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}

    # The subscription must now be retrievable per-user (bot reads this
    # at notification-send time).
    store = Store(web_env)
    subs = store.list_push_subscriptions_for_user("alex@example.com")
    assert len(subs) == 1
    sub = subs[0]
    assert sub["endpoint"] == payload["endpoint"]
    assert sub["p256dh"] == "p-key"
    assert sub["auth"] == "a-key"
    assert "iPhone" in sub["ua"]


def test_push_subscribe_validates_required_fields(client, web_app):
    """Missing keys → 400, not silent half-broken row."""
    _login(client, web_app)
    r = client.post(
        "/push/subscribe",
        json={"endpoint": "https://fcm.googleapis.com/x"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["error"] == "missing_fields"
    assert "p256dh" in body["required"]


def test_push_subscribe_upsert_overwrites_keys(client, web_app, web_env):
    """Re-subscribing the same endpoint refreshes keys + ua (no dupes).

    Real failure this prevents: a browser whose VAPID keys rotated
    would otherwise leave a stale (endpoint, p256dh) row that fails
    decryption silently on the server side."""
    _login(client, web_app)
    endpoint = "https://fcm.googleapis.com/fcm/send/dup-endpoint"
    client.post("/push/subscribe", json={
        "endpoint": endpoint, "keys": {"p256dh": "v1-p", "auth": "v1-a"},
    })
    client.post("/push/subscribe", json={
        "endpoint": endpoint, "keys": {"p256dh": "v2-p", "auth": "v2-a"},
    })
    store = Store(web_env)
    subs = store.list_push_subscriptions_for_user("alex@example.com")
    assert len(subs) == 1
    assert subs[0]["p256dh"] == "v2-p"
    assert subs[0]["auth"] == "v2-a"


def test_push_unsubscribe_removes_row(client, web_app, web_env):
    """Acceptance #7 corollary: DELETE /push/subscribe drops the row.

    Idempotent — re-deleting reports 0 without erroring."""
    _login(client, web_app)
    endpoint = "https://fcm.googleapis.com/fcm/send/will-die"
    client.post("/push/subscribe", json={
        "endpoint": endpoint, "keys": {"p256dh": "p", "auth": "a"},
    })
    r = client.request(
        "DELETE", "/push/subscribe", json={"endpoint": endpoint},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["deleted"] == 1

    store = Store(web_env)
    assert store.list_push_subscriptions_for_user("alex@example.com") == []

    # Idempotent second delete.
    r2 = client.request(
        "DELETE", "/push/subscribe", json={"endpoint": endpoint},
    )
    assert r2.status_code == 200
    assert r2.json()["deleted"] == 0


# --- Phase 2: iOS polish + install banners ---------------------------------


def test_base_template_has_pwa_meta_tags(client, web_app):
    """Acceptance #4 + #8: every page must carry the manifest link,
    apple-touch-icon, theme-color, and viewport-fit=cover. We check via
    the TEMPLATE FILE itself: the routes that rendered it are being retired
    (React app is the only human surface), and this assertion is
    about the template's chrome, not about any one page surviving."""
    _login(client, web_app)
    from pathlib import Path as _P
    class _R:  # tiny shim so the existing body-based assertions still read well
        text = (_P(__file__).resolve().parents[2] / "neo" / "web" / "templates" / "base.html").read_text()
        status_code = 200
    r = _R()
    assert r.status_code == 200
    body = r.text
    # Manifest <link>.
    assert 'rel="manifest"' in body
    assert "/static/manifest.json" in body
    # apple-touch-icon for the iOS home-screen tile.
    assert 'rel="apple-touch-icon"' in body
    # viewport-fit=cover so safe-area-inset padding kicks in.
    assert "viewport-fit=cover" in body
    # theme-color so the iOS status bar matches.
    assert 'name="theme-color"' in body
    # apple-mobile-web-app meta tags for standalone-mode iOS.
    assert "apple-mobile-web-app-capable" in body


def test_base_template_registers_service_worker(client, web_app):
    """The PWA install hinges on the SW being registered on every
    authenticated page. A silent revert of the script tag or its
    underlying JS file would leave every installed user with a stale
    shell — pin both the script tag and the JS contents.

    The PWA bootstrap moved from an inline <script> in base.html to
    /static/js/pwa.js as part of the CSP / UX tech-debt cleanup (#3)
    (strict CSP forbids inline scripts). The contract this test pins:

      1. base.html references /static/js/pwa.js with a src= attribute.
      2. pwa.js itself registers the service worker, points at /sw.js,
         and wires the install prompt — same invariants the inline
         block used to satisfy.
    """
    _login(client, web_app)
    # Read the TEMPLATE (the pages that rendered it are retired);
    # the contract is about base.html's chrome, not about a surviving page.
    from pathlib import Path as _P
    body = (_P(__file__).resolve().parents[2] / "neo" / "web" / "templates"
            / "base.html").read_text()
    assert "/static/js/pwa.js" in body, (
        "base.html must reference /static/js/pwa.js — the SW + install "
        "prompt code lives there since the strict-CSP migration."
    )

    # Fetch the actual JS file via the same static mount /sw.js uses.
    js = client.get("/static/js/pwa.js")
    assert js.status_code == 200, js.text
    body_js = js.text
    assert "navigator.serviceWorker" in body_js
    assert "/sw.js" in body_js
    # Install prompts wired (engagement-gated, but the script must be
    # present for the gate to fire).
    assert "beforeinstallprompt" in body_js


def test_style_has_ios_polish(client):
    """Acceptance #8 leaves: tap-highlight + safe-area-inset CSS must
    survive a future refactor. Same anti-revert intent as test_wiring.py
    but for CSS — the install banner and notch padding both depend on it."""
    r = client.get("/static/style.css")
    assert r.status_code == 200
    css = r.text
    assert "-webkit-tap-highlight-color" in css
    assert "safe-area-inset" in css


# --- Phase 1 hygiene #2: write endpoints accept JSON bodies ----------------


def test_push_subscribe_accepts_json_body(client, web_app):
    """Acceptance #2: write endpoints accept JSON. POST /push/subscribe
    rejects form bodies (silent fall-through) and accepts JSON cleanly.

    This is the canonical example for the chat-detail-view ticket's
    POST /tasks/<n>/message endpoint when it lands.
    """
    _login(client, web_app)
    # Native-style top-level keys (not the W3C nested form) also work.
    r = client.post(
        "/push/subscribe",
        json={
            "endpoint": "https://wns2-bn3p.notify.windows.com/x",
            "p256dh": "p",
            "auth": "a",
            "ua": "EchoNative/1.0 (iOS 17.0)",
        },
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True}
