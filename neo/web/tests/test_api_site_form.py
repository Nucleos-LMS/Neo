"""Tests for the public marketing-site form intake (neo/web/routes/site.py).

Exercises the extensible form registry end-to-end via the real FastAPI app,
with the M365/Graph send mocked so no mail is transmitted. Covers:
  * the generic /api/site/form/{slug} route for a registered form,
  * the back-compat /api/site/demo-request alias,
  * unknown-slug rejection (no mail path reachable for an unknown form),
  * honeypot silent-drop, required-field + email validation,
  * per-IP rate limiting, oversized-body guard,
  * CORS restricted to the org's origin allowlist (org key site_form_origins),
  * the neutral default: an install with no ``site_forms`` has no forms.

Forms are org DATA (org key ``site_forms``); the fixture seeds a neutral
example registry the way an org's seed would.

Hermetic: no Graph token, no network — GraphClient is replaced with a recorder.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _RecordingGraph:
    """Stands in for GraphClient: records send_mail calls, sends nothing."""
    sent: list[dict] = []

    def __init__(self, *a, **k):
        pass

    def send_mail(self, *, to, subject, html, cc=None, reply_to=None):
        _RecordingGraph.sent.append(
            {"to": to, "subject": subject, "html": html, "reply_to": reply_to}
        )


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "site-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "owner@example.org")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")

    import neo.domain.ms_graph as ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _RecordingGraph)
    _RecordingGraph.sent = []

    # Reset the module-level rate-limit state between tests.
    import neo.web.routes.site as site
    site._rl.clear()

    from neo.core import org_config
    org_config._clear_cache()
    org_config.set("site_forms", json.dumps(FORMS), by="test")
    org_config.set("site_form_origins",
                   "https://example.org,https://www.example.org,https://*.pages.dev",
                   by="test")

    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    return TestClient(app, base_url="https://testserver")


FORMS = {
    "demo-request": {"recipient": "sales@example.org", "shape": "contact",
                     "label": "demo request",
                     "subject": "Website demo request — {name} ({org})",
                     "intro": "A new demo request came in from the website."},
    "grant-navigator": {"recipient": "leads@example.org", "shape": "lead",
                        "label": "lead", "subject": "Lead — {agency_name} ({state})",
                        "intro": "A new lead came in."},
}


def _valid_payload(**over):
    p = {
        "fname": "Dana", "lname": "Ruiz", "email": "dana@example.org",
        "org": "Example Agency", "role": "Director", "sector": "Government",
        "msg": "We would like a demo for our team.",
        "website": "",  # honeypot, empty for a real user
    }
    p.update(over)
    return p


def test_generic_route_sends_and_returns_ok(client):
    r = client.post("/api/site/form/demo-request", json=_valid_payload())
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}
    assert len(_RecordingGraph.sent) == 1
    sent = _RecordingGraph.sent[0]
    assert sent["to"] == "sales@example.org"           # org data, server-side
    assert sent["reply_to"] == "dana@example.org"      # requester
    assert "Dana Ruiz" in sent["subject"]
    assert "Example Agency" in sent["subject"]
    assert "We would like a demo" in sent["html"]


def test_backcompat_alias_still_works(client):
    r = client.post("/api/site/demo-request", json=_valid_payload())
    assert r.status_code == 200, r.text
    assert _RecordingGraph.sent[0]["to"] == "sales@example.org"


def test_unknown_slug_is_rejected_before_any_send(client):
    r = client.post("/api/site/form/not-a-real-form", json=_valid_payload())
    assert r.status_code == 404
    assert r.json()["error"] == "unknown_form"
    assert _RecordingGraph.sent == []


def test_honeypot_drops_silently_without_sending(client):
    r = client.post("/api/site/form/demo-request",
                    json=_valid_payload(website="http://spam.example"))
    assert r.status_code == 200
    assert r.json() == {"ok": True}          # bot is not told it was caught
    assert _RecordingGraph.sent == []        # but nothing was actually sent


def test_missing_required_fields(client):
    r = client.post("/api/site/form/demo-request",
                    json=_valid_payload(org="", role=""))
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "missing_fields"
    assert set(body["fields"]) == {"org", "role"}
    assert _RecordingGraph.sent == []


def test_invalid_email(client):
    r = client.post("/api/site/form/demo-request",
                    json=_valid_payload(email="not-an-email"))
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_email"


def test_rate_limit_after_five(client):
    for _ in range(5):
        assert client.post("/api/site/form/demo-request",
                           json=_valid_payload()).status_code == 200
    r = client.post("/api/site/form/demo-request", json=_valid_payload())
    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"


def test_oversized_body_rejected(client):
    big = _valid_payload(msg="x" * (70 * 1024))
    r = client.post("/api/site/form/demo-request", json=big)
    assert r.status_code == 413
    assert r.json()["error"] == "too_large"
    assert _RecordingGraph.sent == []


def test_cors_allowlisted_origin_reflected(client):
    r = client.post("/api/site/form/demo-request", json=_valid_payload(),
                    headers={"origin": "https://www.example.org"})
    assert r.headers.get("access-control-allow-origin") == "https://www.example.org"


def test_cors_pages_dev_preview_allowed(client):
    r = client.options("/api/site/form/demo-request",
                       headers={"origin": "https://example-site.pages.dev"})
    assert r.headers.get("access-control-allow-origin") == "https://example-site.pages.dev"


def test_cors_untrusted_origin_not_reflected(client):
    r = client.post("/api/site/form/demo-request", json=_valid_payload(),
                    headers={"origin": "https://evil.example"})
    # No ACAO header -> the browser blocks the cross-origin read.
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_no_forms_configured_means_no_forms(client):
    """Neutral default: with site_forms unset, every slug is unknown."""
    from neo.core import org_config
    org_config.set("site_forms", "", by="test")
    r = client.post("/api/site/form/demo-request", json=_valid_payload())
    assert r.status_code == 404
    assert r.json()["error"] == "unknown_form"
    r = client.post("/api/site/demo-request", json=_valid_payload())
    assert r.status_code == 404
    assert _RecordingGraph.sent == []


def test_bad_registry_entries_are_skipped(client):
    from neo.core import org_config
    org_config.set("site_forms", json.dumps({
        "Bad Slug!": FORMS["demo-request"],
        "no-recipient": {**FORMS["demo-request"], "recipient": "not an email"},
        "odd-shape": {**FORMS["demo-request"], "shape": "nope"},
        "ok": FORMS["demo-request"],
    }), by="test")
    for slug in ("no-recipient", "odd-shape"):
        r = client.post(f"/api/site/form/{slug}", json=_valid_payload())
        assert r.status_code == 404, slug
    assert client.post("/api/site/form/ok", json=_valid_payload()).status_code == 200
    assert [m["to"] for m in _RecordingGraph.sent] == ["sales@example.org"]


def test_lead_shape_uses_its_fields(client):
    r = client.post("/api/site/form/grant-navigator", json={
        "agency_name": "Example Agency", "state": "XX", "contact_name": "Dana Ruiz",
        "contact_email": "dana@example.org", "website": ""})
    assert r.status_code == 200, r.text
    assert _RecordingGraph.sent[0]["to"] == "leads@example.org"
    assert "Example Agency (XX)" in _RecordingGraph.sent[0]["subject"]
    r = client.post("/api/site/form/grant-navigator", json={"state": "XX", "website": ""})
    assert r.status_code == 422


def test_cors_unlisted_lookalike_not_reflected(client):
    r = client.options("/api/site/form/demo-request",
                       headers={"origin": "https://example.org.evil.test"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_cors_app_host_and_own_origin_allowed(client, monkeypatch):
    from neo.web.routes import site
    monkeypatch.setattr(site, "_own_origin", lambda: "https://echo.example.org")
    assert site._origin_allowed("https://echo.example.org")
    import neo.web.routes.app_ui as app_ui_routes
    monkeypatch.setattr(app_ui_routes, "slug_from_host",
                        lambda h: "some_app" if h.endswith(".apps.example.org") else None)
    assert site._origin_allowed("https://some-app.apps.example.org")
    assert not site._origin_allowed("https://evil.example")
