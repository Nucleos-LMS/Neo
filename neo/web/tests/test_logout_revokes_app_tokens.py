"""Signing out of Neo must also end any app tab already open elsewhere.

Regression: Alex signed out of Neo, clicked an app link he
already had open, and it still loaded — reported as a public-access bug. It
wasn't public (see test_app_ui_surfaces.py for the visibility coverage); a
12h app-UI capability token (neo/web/routes/app_ui.py) simply outlives the
Neo session that minted it, because it is checked on the app's own origin,
which never sees Neo's session cookie. ``/logout`` and ``/auth/logout-one``
now call ``org_apps.revoke_app_tokens`` for every identity being signed out,
so an already-open app tab is cut off on its very next request.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pytest  # noqa: E402


@pytest.fixture()
def org_apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "logout-appui.db"))
    import importlib
    from neo.domain import org_apps as mod
    importlib.reload(mod)
    return mod


@pytest.fixture()
def auth_routes(org_apps):  # noqa: ARG001 — ensures the same state.db is seen
    import importlib
    import neo.web.routes.auth as mod
    importlib.reload(mod)
    return mod


def test_revoke_app_tokens_sets_a_cutoff_in_the_past_to_now(org_apps):
    assert org_apps.app_tokens_revoked_at("alex@example.com") == 0.0
    before = time.time()
    org_apps.revoke_app_tokens("ALEX@example.com")  # case-insensitive
    after = time.time()
    cutoff = org_apps.app_tokens_revoked_at("alex@example.com")
    assert int(before) <= cutoff <= after + 1


def test_logout_helper_revokes_every_identity_passed(auth_routes, org_apps):
    auth_routes._revoke_app_tokens("alex@example.com", "logan.example@example.com")
    assert org_apps.app_tokens_revoked_at("alex@example.com") > 0
    assert org_apps.app_tokens_revoked_at("logan.example@example.com") > 0
    assert org_apps.app_tokens_revoked_at("casey.example@example.com") == 0.0


def test_logout_helper_ignores_falsy_emails_without_crashing(auth_routes):
    auth_routes._revoke_app_tokens(None, "", "  ")


def test_an_already_open_app_tab_is_cut_off_after_logout(monkeypatch, tmp_path,
                                                          org_apps, auth_routes):
    """End-to-end across the two modules: a token minted before logout stops
    working; a token minted after a fresh sign-in keeps working."""
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "{slug}.apps.echo.test")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://echo.test")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    import importlib
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)

    owner = "blair@example.com"
    org_apps.add_app(
        {"slug": "acme_tool", "display_name": "Acme Tool", "kind": "app",
         "identity_mode": "org", "category": "Other"},
        created_by=owner,
    )
    app_ui_mod.put_file("acme_tool", "index.html", b"<h1>hi</h1>", actor=owner)

    old_tok = ui_routes.mint_token("acme_tool", owner)
    assert ui_routes._authorized(
        _FakeRequest(f"acme-tool.apps.echo.test"), old_tok) is not None

    auth_routes._revoke_app_tokens(owner)

    assert ui_routes._authorized(
        _FakeRequest("acme-tool.apps.echo.test"), old_tok) is None

    # Crosses itsdangerous's whole-second timestamp boundary — a token
    # minted in the SAME second as the revocation is deliberately treated
    # as revoked too (see app_ui._authorized), and a real sign-in is never
    # that fast anyway.
    time.sleep(1.1)
    new_tok = ui_routes.mint_token("acme_tool", owner)
    assert ui_routes._authorized(
        _FakeRequest("acme-tool.apps.echo.test"), new_tok) is not None


class _FakeRequest:
    """The one attribute ``_authorized``/``request_host`` reads: the Host
    header. A real Starlette Request is unnecessary for this check."""

    def __init__(self, host: str):
        self.headers = {"host": host}
        self.url = type("U", (), {"hostname": host})()
