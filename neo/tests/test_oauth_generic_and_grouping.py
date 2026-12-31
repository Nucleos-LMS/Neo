"""R2b — generic OAuth refresh, and one card per service.

Two findings drove this.

**OAuth was never as special as I claimed.** I had filed it as "not
self-serve". But the sign-in and callback routes are already generic (one
pair, any provider), and token refresh is not per-provider logic at all: four
hand-written forms existed, yet Notion's own comment calls it *"the OAuth 2.0
standard refresh-token grant"* and the only difference from Google is whether
the client credentials ride in a Basic header or the form body. That is RFC
6749's client_secret_basic vs client_secret_post — one implementation and a
two-value flag.

**Duplicated cards.** Alex: *"I see duplicated org apps."* Three
different problems wore the same face; only the method pairs are fixed here.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import pytest
@pytest.fixture()
def creds(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("NEO_CREDS_DIR", d)
    return Path(d)


def _integ(**over):
    from neo.core import integrations_registry as reg
    base = dict(slug="acme_o", display_name="Acme", kind="oauth",
                identity_mode="personal", token_file="acme_o_token.json")
    base.update(over)
    return reg.Integration(**base)


# --- the generic refresh ------------------------------------------------------

def test_credentials_in_the_form_body(creds):
    """RFC 6749 client_secret_post — what Google and MS use."""
    from neo.core import integrations_registry as reg
    (creds / "c.json").write_text(json.dumps({
        "client_id": "cid", "client_secret": "csec",
        "token_endpoint": "https://auth.acme.com/token"}))
    ep, form, hdr = reg._generic_refresh_form(
        _integ(oauth_client_file="c.json"), {}, "RT")
    assert ep == "https://auth.acme.com/token"
    assert form == {"grant_type": "refresh_token", "refresh_token": "RT",
                    "client_id": "cid", "client_secret": "csec"}
    assert hdr == {}


def test_credentials_in_a_basic_header(creds):
    """RFC 6749 client_secret_basic — what Notion uses. Same grant."""
    import base64
    from neo.core import integrations_registry as reg
    (creds / "c.json").write_text(json.dumps({
        "client_id": "cid", "client_secret": "csec",
        "token_endpoint": "https://auth.acme.com/token",
        "client_auth": "basic"}))
    _, form, hdr = reg._generic_refresh_form(
        _integ(oauth_client_file="c.json"), {}, "RT")
    assert "client_id" not in form, "credentials must not ALSO be in the body"
    expected = base64.b64encode(b"cid:csec").decode()
    assert hdr["Authorization"] == f"Basic {expected}"


def test_the_token_blob_wins_over_the_client_file(creds):
    """A provider that rotates its token endpoint records it on the token."""
    from neo.core import integrations_registry as reg
    (creds / "c.json").write_text(json.dumps({
        "client_id": "cid", "token_endpoint": "https://old/token"}))
    ep, _, _ = reg._generic_refresh_form(
        _integ(oauth_client_file="c.json"),
        {"token_uri": "https://new/token"}, "RT")
    assert ep == "https://new/token"


@pytest.mark.parametrize("cfg,expect", [
    ({"client_id": "cid"}, "token endpoint"),
    ({"token_endpoint": "https://x/t"}, "client id"),
])
def test_missing_pieces_produce_actionable_errors(creds, cfg, expect):
    """"refresh failed" with no reason is what sends someone reading source."""
    from neo.core import integrations_registry as reg
    (creds / "c.json").write_text(json.dumps(cfg))
    with pytest.raises(reg.RefreshError, match=expect):
        reg._generic_refresh_form(_integ(oauth_client_file="c.json"), {}, "RT")


def test_the_hand_written_handlers_are_untouched():
    """They have quirks worth not disturbing (Google reads client id/secret
    from the token blob first) and their own tests. The generic branch is what lets everything ELSE refresh."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "integrations_registry.py").read_text()
    for fn in ("_google_refresh_form", "_ms_graph_refresh_form",
               "_notion_refresh_form"):
        assert f"def {fn}(" in src
    assert "No refresh handler registered" not in src, (
        "an unmapped slug used to be a dead end; that is the whole fix"
    )


# --- the setup wizard ---------------------------------------------------------

def test_setup_surfaces_runtime_records_not_just_builtins():
    """The org-level half of a connection (an OAuth client, a service-account
    JSON) is set up on this one screen — and a runtime record never appeared
    on it, so that half was unreachable for records."""
    for rel in (("neo", "web", "routes", "setup.py"), ("neo", "web", "routes", "integrations.py")):
        src = (Path(__file__).resolve().parents[2].joinpath(*rel)).read_text()
        assert "all_integrations(viewer=" in src, rel
        assert "for integ in reg.REGISTRY:" not in src, rel
        assert "for integ in registry.REGISTRY:" not in src, rel


# --- one card per service -----------------------------------------------------

def test_method_pairs_fold_into_one_card():
    from neo.core import integrations_registry as reg
    from neo.web import app_catalog
    cat = app_catalog.catalog_payload(reg.list_groups("alex@example.com"))
    by_id = {a["id"]: a for a in cat["apps"]}
    for app_id, slugs in [
        ("salesforce", {"salesforce", "salesforce_browser"}),
        ("facebook", {"facebook_browser", "facebook_marketplace"}),
        ("airbnb", {"airbnb_browser", "airbnb_devon_browser"}),
    ]:
        assert app_id in by_id, f"{app_id} should be one card"
        # A per-person row retired from the registry drops out of its card.
        slugs = {s for s in slugs if reg.get_integration(s)}
        got = {c["slug"] for c in by_id[app_id]["connections"]}
        assert got == slugs, (app_id, got)


def test_genuinely_different_services_are_not_folded():
    """booking/hotels are DIFFERENT services whose modules happen to be
    byte-identical clones — a code problem, not a card problem. And
    youtube/workspace-admin are distinct products with their own consent
    screens. Folding either would hide a real distinction."""
    from neo.web import app_catalog
    m = app_catalog.SLUG_TO_APP
    assert m.get("booking_browser", "booking_browser") != m.get("hotels_browser", "hotels_browser")
    assert m.get("google_youtube") != m.get("google_primary")


def test_a_multi_method_app_renders_its_connections_as_rows():
    """Without multi_account the card collapses to a single status and the
    other method becomes unreachable."""
    from neo.web import app_catalog
    for app_id in ("facebook", "airbnb", "google"):
        assert app_catalog.APPS[app_id].multi_account, app_id
