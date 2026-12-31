"""The method ladder: an app has SEVERAL ways in, ranked, each with a status.

The bug these pin: a non-admin opened Connections, saw one
Salesforce row whose OAuth client was never provisioned, and tapped a Connect
button that could only 503 — while ``salesforce_browser``, which ships and
needs no admin, was nowhere on the page. Method must be a property of the app,
blocked must be its own state, and the browser floor must exist for free.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.web import connect_flow  # noqa: E402

# A floor map the tests control, so they don't depend on which platforms the
# deployment happens to have.
FLOOR = {"salesforce": "salesforce", "airbnb": "airbnb"}


def _oauth_row(**kw):
    row = {
        "slug": "salesforce", "kind": "oauth", "status": "disconnected",
        "display_name": "Salesforce", "oauth_client_configured": True,
        "start_route": "/auth/salesforce/start", "category": "Sales & CRM",
    }
    row.update(kw)
    return row


def test_unprovisioned_oauth_is_unavailable_not_disconnected():
    """A row the viewer CANNOT act on must not render as one they can."""
    rows = [_oauth_row(oauth_client_configured=False,
                       blocked_reason="Salesforce needs a connected app.",
                       who_can_fix="super_admin")]
    ladder = connect_flow.ladder_for("salesforce", rows, floor=FLOOR)
    oauth = next(m for m in ladder["methods"] if m["type"] == "oauth")
    assert oauth["status"] == "unavailable"
    assert oauth["who_can_fix"] == "super_admin"
    assert "connected app" in (oauth["reason"] or "")


def test_browser_floor_exists_without_a_second_registry_row():
    """login_url is the only thing a streamed sign-in needs, so declaring one
    IS the method. No second row, no deploy."""
    ladder = connect_flow.ladder_for(
        "salesforce", [_oauth_row(oauth_client_configured=False)], floor=FLOOR)
    browser = next(m for m in ladder["methods"] if m["type"] == "browser")
    assert browser["status"] == "available"
    assert browser["start_route"] == "/browser-session/salesforce"


def test_blocked_api_falls_through_to_browser_automatically():
    """The regression itself: with the API blocked the app is still READY,
    and the method Neo picks is the one that needs no admin."""
    ladder = connect_flow.ladder_for(
        "salesforce", [_oauth_row(oauth_client_configured=False)], floor=FLOOR)
    assert ladder["status"] == "ready"
    assert ladder["chosen"]["type"] == "browser"


def test_ladder_keeps_the_strongest_method_on_top_even_when_blocked():
    """The ladder is a narrative — 'the best way is blocked, so Neo is using
    this one' — which only reads right in rank order."""
    ladder = connect_flow.ladder_for(
        "salesforce", [_oauth_row(oauth_client_configured=False)], floor=FLOOR)
    assert [m["type"] for m in ladder["methods"]] == ["oauth", "browser"]


def test_a_live_connection_floats_above_a_stronger_unused_method():
    rows = [_oauth_row(oauth_client_configured=False),
            {"slug": "salesforce_browser", "kind": "browser_session",
             "status": "connected", "display_name": "Salesforce (browser session)",
             "identity": "alex@example.com"}]
    ladder = connect_flow.ladder_for("salesforce", rows, floor=FLOOR)
    assert ladder["methods"][0]["type"] == "browser"
    assert ladder["status"] == "connected"
    assert ladder["chosen"]["account"] == "alex@example.com"


def test_an_existing_browser_row_is_not_duplicated_by_the_floor():
    rows = [{"slug": "salesforce_browser", "kind": "browser_session",
             "status": "disconnected", "display_name": "Salesforce"}]
    ladder = connect_flow.ladder_for("salesforce", rows, floor=FLOOR)
    assert [m["type"] for m in ladder["methods"]].count("browser") == 1


def test_everything_blocked_names_who_can_unblock_it():
    """The honest worst case gets a person, not a shrug."""
    rows = [_oauth_row(slug="brex", kind="oauth", display_name="Brex",
                       oauth_client_configured=False, who_can_fix="super_admin")]
    ladder = connect_flow.ladder_for("brex", rows, floor={})
    assert ladder["status"] == "needs_setup"
    assert ladder["blocked_by"] == "super_admin"
    assert ladder["chosen"] is None


def test_expired_reads_as_needs_auth_not_as_a_fresh_connect():
    rows = [_oauth_row(status="expired")]
    ladder = connect_flow.ladder_for("salesforce", rows, floor=FLOOR)
    assert ladder["status"] == "expired"
    assert ladder["status_label"] == "Needs auth"


def test_attach_folds_a_ladder_onto_every_catalog_app():
    catalog = {
        "apps": [{"id": "salesforce", "connections": [_oauth_row()]}],
        "available": [{"id": "airbnb"}],
    }
    out = connect_flow.attach(catalog)
    assert out["apps"][0]["chosen"]["type"] == "oauth"
    # An app with no connections still gets whatever floor exists.
    assert "methods" in out["available"][0]


def test_status_for_marks_an_unprovisioned_row_blocked(monkeypatch, tmp_path):
    """The blocked fact comes from ONE place — status_for — so the ladder and
    the row can never disagree about whether a button is live."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    from neo.core import integrations_registry as reg

    integ = reg.get_integration("salesforce")
    st = reg.status_for(integ, "someone@example.com")
    assert st["oauth_client_configured"] is False
    assert st["who_can_fix"] == "super_admin"
    assert "connected app" in (st["blocked_reason"] or "")


def test_a_method_with_nowhere_to_start_is_not_offered():
    """A workspace service account is provisioned by an admin, not signed
    into from a Connect button. Offering it anyway is the dead button again,
    wearing a different label."""
    rows = [{"slug": "google_drive_sa", "kind": "service_account",
             "status": "disconnected", "display_name": "Google service account"}]
    ladder = connect_flow.ladder_for("gsa", rows, floor={})
    sa = ladder["methods"][0]
    assert sa["status"] == "unavailable" and sa["who_can_fix"] == "super_admin"
    assert ladder["chosen"] is None


def test_an_api_key_needs_no_route_because_the_field_is_the_route():
    rows = [{"slug": "drata", "kind": "api_key", "status": "disconnected",
             "display_name": "Drata"}]
    ladder = connect_flow.ladder_for("drata", rows, floor={})
    assert ladder["chosen"]["type"] == "api_key"


def test_a_routeless_browser_row_is_repaired_not_duplicated():
    """Backfill the floor's route onto the broken row. Two browser methods
    side by side — one dead, one live — is worse than either."""
    rows = [{"slug": "salesforce_browser", "kind": "browser_session",
             "status": "disconnected", "display_name": "Salesforce"}]
    ladder = connect_flow.ladder_for("salesforce", rows, floor=FLOOR)
    browsers = [m for m in ladder["methods"] if m["type"] == "browser"]
    assert len(browsers) == 1
    assert browsers[0]["status"] == "available"
    assert browsers[0]["start_route"] == "/browser-session/salesforce"


def test_the_real_floor_resolves_salesforce_without_a_stub():
    """Every other test here hands ``floor=`` a stub, which means none of them
    would notice if the PRODUCTION map stopped resolving.

    That map is the whole fix: ``browser_platforms()`` is what gives a
    non-admin a way into Salesforce when the org's OAuth client was never
    provisioned. It is derived — ``social_browser.PLATFORMS`` key ->
    ``app_catalog.SLUG_TO_APP`` -> app id — so a rename at either end drops
    the floor silently and the dead button comes back with no test failing.
    Pin the real lookup.
    """
    floor = connect_flow.browser_platforms()
    assert floor.get("salesforce") == "salesforce"

    ladder = connect_flow.ladder_for(
        "salesforce", [_oauth_row(oauth_client_configured=False)])  # no stub
    assert ladder["status"] == "ready"
    assert ladder["chosen"]["type"] == "browser"
    assert ladder["chosen"]["start_route"] == "/browser-session/salesforce"
