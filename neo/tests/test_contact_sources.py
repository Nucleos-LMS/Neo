"""Contact lookups are asked of whichever apps offer them. The ids on the card,
their order and the sign-in route order are stored or shared, so they must not
move when a service's code does."""
from __future__ import annotations

import pytest

from neo.core import app_capabilities


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    return tmp_path


def test_card_order_and_ids_are_unchanged():
    from neo.web.routes import contacts
    rows = contacts._sources()
    assert list(rows) == ["office365", "google", "hubspot", "salesforce", "slack",
                          "clickup", "linkedin"]
    assert [r["label"] for r in rows.values()] == [
        "Office 365", "Google", "HubSpot", "Salesforce", "Slack", "ClickUp", "LinkedIn"]
    assert {k for k, r in rows.items() if r.get("browser_fallback")} == {
        "salesforce", "linkedin"}


def test_connected_follows_the_same_files(home, monkeypatch):
    by_id = {c.source: c for c in app_capabilities.contact_sources()}
    assert [by_id[s].connected("") for s in ("hubspot", "slack", "clickup")] == [False] * 3
    (home / "hubspot.json").write_text('{"access_token": "invented"}')
    (home / "clickup_token.json").write_text("{}")
    from neo.core import connections
    monkeypatch.setattr(connections, "_primary", lambda: "alex@example.com")
    assert by_id["hubspot"].connected("alex@example.com")
    assert not by_id["hubspot"].connected("")      # nobody signed in gets no key
    assert not by_id["clickup"].connected("")      # the flag is the gate
    (home / "clickup_enabled.flag").touch()
    assert by_id["clickup"].connected("alex@example.com")
    # A personal account answers for nobody who is not signed in.
    assert not by_id["salesforce"].connected("")
    assert by_id["salesforce"].lookup("a@example.com", "", "") == {"status": "disconnected"}


def test_a_stored_profile_link_comes_from_whichever_app_has_one(monkeypatch):
    from neo.domain.app_plugins.linkedin_browser import contacts as li

    def source(name, link):
        return app_capabilities.ContactSource(
            source=name, label=name, order=1, connected=bool, lookup=dict, profile_link=link)

    def broken(email, name, viewer):
        raise RuntimeError("down")

    monkeypatch.setattr(app_capabilities, "contact_sources", lambda: [
        source("a", None), source("b", broken),
        source("c", lambda e, n, v: "www.linkedin.com/in/invented")])
    got = li.lookup("a@example.com", "", browser=False)
    assert got["url"] == "https://www.linkedin.com/in/invented"
    monkeypatch.setattr(app_capabilities, "contact_sources", lambda: [
        source("d", lambda e, n, v: "https://elsewhere.example/x")])
    assert li.lookup("a@example.com", "Ann", browser=False)["status"] == "link"


def test_salesforce_sign_in_answers_on_its_own_route_first(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "invented-secret-for-tests-only")
    from neo.web.app import create_app
    paths = [getattr(r, "path", "") for r in create_app().routes]
    generic = [i for i, p in enumerate(paths) if p.startswith("/auth/{")]
    assert "/auth/salesforce/start" in paths
    assert generic and paths.index("/auth/salesforce/callback") < min(generic)


def test_the_shared_page_is_closed_even_when_the_lookup_fails(monkeypatch):
    import types

    from neo.domain import contacts_browser as cb
    closed = []
    browser = types.SimpleNamespace(
        new_context=lambda **kw: types.SimpleNamespace(new_page=lambda: kw["storage_state"]),
        close=lambda: closed.append("browser"))
    pw = types.SimpleNamespace(
        chromium=types.SimpleNamespace(launch=lambda **kw: browser),
        stop=lambda: closed.append("driver"))
    monkeypatch.setattr(cb, "_social_browser", lambda: types.SimpleNamespace(
        _require_playwright=lambda: lambda: types.SimpleNamespace(start=lambda: pw)))
    with pytest.raises(ZeroDivisionError), cb.page("state") as page:
        assert page == "state"
        1 / 0
    assert closed == ["browser", "driver"]
