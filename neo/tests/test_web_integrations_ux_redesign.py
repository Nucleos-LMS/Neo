"""Tests for the /integrations dashboard UX redesign.

Covers acceptance criteria from
``bugs/integrations-dashboard-ux-redesign.md``:

  - test_integrations_groups_by_category
  - test_integrations_summary_counts_correct
  - test_integrations_template_renders_logos

Hermetic: no real HTTP, no real credentials dir. Reuses the same
``NEO_CREDS_DIR`` override the original
test_vulcan_integrations_route.py file uses.
"""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures — same shape as the sibling test file.
# ---------------------------------------------------------------------------


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    return {"db_path": db_path, "creds_dir": creds}


@pytest.fixture
def registry(web_env):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    return reg


@pytest.fixture
def web_app(web_env, registry):
    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    import neo.web.routes.integrations as integ_route_mod
    importlib.reload(integ_route_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _write_token(creds: Path, name: str, blob: dict) -> Path:
    p = creds / name
    p.write_text(json.dumps(blob))
    return p


def _write_flag(creds: Path, name: str) -> Path:
    p = creds / name
    p.touch()
    return p


# ---------------------------------------------------------------------------
# Acceptance criterion #4 (route) + #5 (registry): groups payload.
# ---------------------------------------------------------------------------


def test_integrations_groups_by_category(registry):
    """``list_groups()`` must group the registry by category, in the
    canonical order, and every registry slug must appear in exactly one
    group. The flat ``rows`` field stays for back-compat."""
    payload = registry.list_groups()
    assert "groups" in payload, "list_groups must expose a groups key"
    assert "rows" in payload, "list_groups must preserve back-compat 'rows'"
    assert "summary" in payload

    # Categories rendered in CATEGORY_ORDER, skipping any not present.
    seen_categories = [g["title"] for g in payload["groups"]]
    canonical_order = [c for c in registry.CATEGORY_ORDER if c in seen_categories]
    assert seen_categories == canonical_order, (
        f"groups out of order: got {seen_categories}, want {canonical_order}"
    )

    # Every slug appears in exactly one group, with the registry's slug
    # ordering preserved within each category.
    flat_slugs = [r["slug"] for g in payload["groups"] for r in g["rows"]]
    # all_integrations = committed rows + runtime records (Slack is a shipped
    # record, no longer a REGISTRY row).
    registry_slugs = [i.slug for i in registry.all_integrations()]
    assert sorted(flat_slugs) == sorted(registry_slugs), (
        f"group rows don't match the integration set: {flat_slugs} vs {registry_slugs}"
    )
    assert len(flat_slugs) == len(set(flat_slugs)), "slug appears in >1 group"

    # Each row carries its category + icon (for template rendering).
    for g in payload["groups"]:
        for r in g["rows"]:
            assert r["category"] == g["title"]
            assert "icon" in r, f"row {r['slug']} missing icon for template"

    # The ticket pins these category/slug mappings — assert each.
    by_slug = {r["slug"]: r for g in payload["groups"] for r in g["rows"]}
    assert by_slug["google_primary"]["category"] == "Identity & login"
    assert by_slug["google_gmail_compose"]["category"] == "Identity & login"
    # A per-person identity row (if this tree still ships one) is identity too.
    for slug in ("google_altpersonal", "google_personal"):
        if slug in by_slug:
            assert by_slug[slug]["category"] == "Identity & login"
    assert by_slug["google_drive_sa"]["category"] == "Identity & login"
    assert by_slug["ms_graph"]["category"] == "Microsoft 365"
    assert by_slug["readai"]["category"] == "Meetings"
    assert by_slug["hubspot"]["category"] == "Sales & CRM"
    assert by_slug["salesforce"]["category"] == "Sales & CRM"
    assert by_slug["brex"]["category"] == "Finance"
    assert by_slug["clickup"]["category"] == "Productivity"
    assert by_slug["dropbox_sign"]["category"] == "Productivity"
    assert by_slug["notion"]["category"] == "Productivity"


# ---------------------------------------------------------------------------
# Acceptance criterion: global + per-category counts match row statuses.
# ---------------------------------------------------------------------------


def test_integrations_summary_counts_correct(client, web_app, web_env, registry):
    """Seed a known mix of connected / expired / disconnected tokens and
    verify the global summary line + per-category counters match. The
    counts are what Alex scans first on his phone — a wrong number here
    is worse than a slow refresh."""
    creds = web_env["creds_dir"]
    now = int(time.time())
    future = now + 3600
    past = now - 50

    # Identity & login: 2 connected (primary, drive_sa), 1 needs-refresh
    # (gmail_compose), 1 disconnected (altpersonal — token present but
    # no flag → status_for() treats as disconnected so Enable is
    # reachable).
    _write_token(creds, "oauth_tokens.json", {
        "access_token": "at", "refresh_token": "rt",
        "expires_at": future, "email": "alex@example.com",
    })
    _write_token(creds, "gdrive-sa.json", {
        "client_email": "mailbox1016@mail.example",
    })
    # gmail_compose is the needs-refresh case: expired with NO refresh
    # token, i.e. genuinely stuck — the human has to reconnect. ms_graph
    # used to fill this bucket, but it carries auto_refresh=True, and a
    # past-expiry stamp on an auto-refreshing token is normal (the next API
    # call mints a fresh one), so status_for now reports it connected and
    # there is nothing actionable to show.
    _write_token(creds, "oauth_tokens_gmail.json", {
        "access_token": "at", "expires_at": past,
    })
    # altpersonal: token present, flag absent → disconnected
    _write_token(creds, "oauth_tokens_gmail_altpersonal.json", {
        "access_token": "at", "refresh_token": "rt",
        "expires_at": future, "email": "person02@example.com",
    })

    # Microsoft 365: 1 expired (needs refresh).
    _write_token(creds, "ms_graph_token.json", {
        "access_token": "old", "refresh_token": "rt",
        "expires_at": past,
    })
    _write_flag(creds, "ms_graph_enabled.flag")

    # Meetings: connected.
    _write_token(creds, "readai_token.json", {
        "access_token": "at", "refresh_token": "rt",
        "expires_at": future, "email": "alex@example.com",
    })
    _write_flag(creds, "readai_enabled.flag")

    # Sales & CRM: hubspot connected, salesforce disconnected.
    _write_token(creds, "hubspot.json", {"api_key": "pk_existing"})
    # salesforce: no file → disconnected

    # Finance: brex disconnected.
    # Productivity: clickup connected, dropbox_sign disconnected.
    _write_token(creds, "clickup_token.json", {"api_key": "pk_existing"})
    _write_flag(creds, "clickup_enabled.flag")


    payload = registry.list_groups()
    summary = payload["summary"]

    # Verify cross-tally: sum-of-statuses == sum-of-summary-buckets.
    rows = [r for g in payload["groups"] for r in g["rows"]]
    by_status = {"connected": 0, "expired": 0, "disconnected": 0}
    for r in rows:
        by_status[r["status"]] += 1

    assert summary["connected"] == by_status["connected"]
    assert summary["needs_refresh"] == by_status["expired"]
    assert summary["disconnected"] == by_status["disconnected"]
    assert summary["total"] == len(rows) == len(registry.all_integrations())
    # The seeded fixture pins an exact mix so a regression in status_for
    # surfaces here. Everything not seeded above falls into the disconnected
    # bucket, so that number tracks the registry's size; the two ACTIONABLE
    # buckets are pinned exactly.
    assert summary["connected"] == 6   # +ms_graph, which auto-refreshes
    assert summary["needs_refresh"] == 1  # gmail_compose: expired, no refresh token
    assert summary["disconnected"] == summary["total"] - 7

    # Per-category counters add up to that group's total.
    for g in payload["groups"]:
        assert g["connected"] + g["needs_refresh"] + g["disconnected"] == g["total"]

    # And the rendered page surfaces those numbers in the summary line
    # so Alex can scan them on his phone.
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    body = r.text
    assert f"{summary['connected']} of {summary['total']} connected" in body
    assert f"{summary['needs_refresh']} needs refresh" in body
    assert f"{summary['disconnected']} disconnected" in body
    # Per-category counter for Microsoft 365 (1 of 1 connected → 0 of 1).
    assert "0 of 1 connected" in body, (
        "Microsoft 365 group with 1 expired row should report 0 of 1 connected"
    )


# ---------------------------------------------------------------------------
# Acceptance criterion #2: logos are real SVGs, self-hosted, in /static/icons.
# ---------------------------------------------------------------------------


def test_integrations_template_renders_logos(
    client, web_app, web_env, registry,
):
    """Every category section renders an <img src="/static/icons/<icon>.svg">
    for at least one row, and the file actually exists in the worktree
    (no broken images, no external CDN URLs)."""
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    body = r.text

    # The page MUST self-host its logos. A regression that re-introduced
    # a CDN link would defeat the constraint in the ticket (no external
    # script tags, no offsite assets).
    web_static = (
        Path(_REPO_ROOT) / "neo" / "web" / "static" / "icons"
    )
    assert web_static.is_dir(), "neo/web/static/icons must exist"

    icons_seen: set[str] = set()
    for integ in registry.REGISTRY:
        # The registry's icon stem is the bare filename without the
        # extension; the route inlines it into the template as
        # /static/icons/<stem>.svg.
        assert integ.icon, (
            f"{integ.slug} has no icon — every registry entry needs one "
            "so the dashboard never shows an empty logo slot"
        )
        expected_src = f"/static/icons/{integ.icon}.svg"
        assert expected_src in body, (
            f"{integ.slug}: expected logo {expected_src} not rendered"
        )
        icons_seen.add(integ.icon)

    # And every referenced icon stem has a real file under the static dir.
    for stem in icons_seen:
        p = web_static / f"{stem}.svg"
        assert p.is_file(), f"icon {p} referenced by template but missing"
        # Sanity: file is a real SVG, not a stub or HTML 404.
        head = p.read_text()[:128]
        assert "<svg" in head, f"{p} doesn't look like an SVG: {head!r}"

    # No external CDN brand-icon URLs (constraint: self-hosted only).
    body_lc = body.lower()
    assert "cdn.simpleicons.org" not in body_lc
    # The base template intentionally loads alpinejs from a CDN; we only
    # forbid icon-style external image URLs inside the integrations page.
    icon_section = body.split("<section class=\"integrations\"", 1)[-1]
    assert "https://" not in icon_section or "alpinejs" not in icon_section.lower()
    # Concretely: no <img src="https://...> for the logos.
    assert 'src="https://' not in icon_section, (
        "no logo may be served from an external host — all SVGs are self-hosted"
    )
