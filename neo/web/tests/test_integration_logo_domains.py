"""Connected-app logos and open links come from the site the connection signs
into, never a domain squashed out of its display name (that gives a letter
placeholder from a made-up host such as "slacksearchyourdms.com")."""
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

import pytest
from neo.web.routes import api


class _SB:
    PLATFORMS = {
        "airbnb": {"login_url": "https://www.airbnb.com/login"},
        "booking": {"login_url": "https://account.booking.com/sign-in"},
        "readai_billing": {"login_url": "https://app.read.ai/analytics/login?echo_login=1"},
        "evil": {"login_url": "http://example.com/"},
    }


@pytest.fixture(autouse=True)
def _platforms(monkeypatch):
    from neo.web.routes import browser_session
    monkeypatch.setattr(browser_session, "_social_browser", lambda: _SB)


def _row(slug, name, start_route=None, kind="browser_session"):
    return {"slug": slug, "display_name": name, "start_route": start_route, "kind": kind}


@pytest.mark.parametrize("row,domain", [
    (_row("airbnb_browser", "Airbnb (browser session)", "/browser-session/airbnb"), "airbnb.com"),
    (_row("booking_browser", "Booking.com (browser session)", "/browser-session/booking"), "booking.com"),
    (_row("readai_billing", "Read AI Billing"), "read.ai"),
    (_row("slack", "Slack search your DMs", kind="oauth"), "slack.com"),
    (_row("anthropic_cost", "Anthropic Cost API", kind="api_key"), "anthropic.com"),
    # Unknown, no URL anywhere: NO name guess ("Product13" became
    # opsboard.example, an unrelated company). The tile shows its glyph instead.
    (_row("zz_nowhere", "Zed (browser session)"), None),
    (_row("opsboard", "Product13", kind="api_key"), None),
    (_row("metabase", "Metabase", kind="api_key"), "metabase.com"),
])
def test_domain_is_the_real_site(row, domain):
    assert api._integration_domain(row) == domain


def test_open_url_strips_neo_marker_and_needs_https():
    assert api._integration_open_url(_row("readai_billing", "x")) == "https://app.read.ai/analytics/login"
    assert api._integration_open_url(_row("evil", "x")) is None          # http is refused
    assert api._integration_open_url(_row("zz_nowhere", "x")) is None


def test_platform_comes_from_start_route_then_slug():
    assert api._integration_platform(_row("airbnb_browser", "x", "/browser-session/airbnb")) == "airbnb"
    assert api._integration_platform(_row("readai_billing", "x")) == "readai_billing"
    assert api._integration_platform(_row("nope", "x", "/browser-session/missing")) is None


def test_registrable_handles_subdomains_and_two_label_suffixes():
    assert api._registrable("acme.my.salesforce.com") == "salesforce.com"
    assert api._registrable("shop.example.co.uk") == "example.co.uk"
    assert api._registrable("localhost") is None
