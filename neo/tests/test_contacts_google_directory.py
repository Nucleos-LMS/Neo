"""Contacts must use the Google Workspace DIRECTORY (already connected via
the google_admin grant) — Alex: "doesn't Google have a contacts
directory and it's already connected?" Plus the People API path stays
scope-gated so an ungranted org degrades to [] instead of erroring."""
import sys
from pathlib import Path


import pytest

pytest.importorskip("fastapi")
from neo.web.routes import api as api_mod  # noqa: E402


class _FakeAdmin:
    def __init__(self, *, user):
        assert user

    def list_users(self, show_deleted=False):
        return [
            {"email": "quinn.example@example.com", "name": "Quinn Example"},
            {"email": "rowan.example@example.com", "name": "Rowan Example"},
            {"email": "gone@example.com", "name": "Gone Person", "suspended": True},
        ]


@pytest.fixture(autouse=True)
def _clear_cache():
    api_mod._DIR_CACHE.clear()
    yield
    api_mod._DIR_CACHE.clear()


def _dirs():
    from neo.core import app_capabilities
    found = [d for d in app_capabilities.directories() if d.source == "google_directory"]
    assert found, "the google_admin plugin must offer a directory"
    return found[0]


def test_directory_matches_name_and_email(monkeypatch):
    # Patch the class on the real module; monkeypatch restores it after.
    from neo.domain.app_plugins.google_admin import client as google_admin
    monkeypatch.setattr(google_admin, "GoogleAdminClient", _FakeAdmin)
    hits = api_mod._contacts_directory(_dirs(), "quin", "alex@example.com")
    assert [h["email"] for h in hits] == ["quinn.example@example.com"]
    assert hits[0]["source"] == "google_directory"
    # suspended accounts never surface
    assert api_mod._contacts_directory(_dirs(), "gone", "alex@example.com") == []


def test_directory_unavailable_is_silent(monkeypatch):
    from neo.domain.app_plugins.google_admin import client as google_admin
    class _Boom:
        def __init__(self, *, user): raise RuntimeError("not connected")
    monkeypatch.setattr(google_admin, "GoogleAdminClient", _Boom)
    assert api_mod._contacts_directory(_dirs(), "quinn", "alex@example.com") == []


def test_people_api_needs_contacts_scope(monkeypatch, tmp_path):
    tok = tmp_path / "google_primary.json"
    tok.write_text('{"access_token": "x", "scope": "https://www.googleapis.com/auth/drive"}')
    # Patch the ATTRIBUTE on the real module — never swap the module object in
    # sys.modules: any module that imports `connections` while a stub is
    # installed binds the stub for the rest of the session (that leak broke
    # unrelated suites).
    from neo.core import connections as real_conn
    monkeypatch.setattr(real_conn, "token_path", lambda user, slug: tok)
    # drive-only scope → no contacts lookup attempted
    assert api_mod._contacts_google("quinn", "alex@example.com") == []


def test_the_sharing_rule_is_asked_before_the_directory(monkeypatch):
    """The sign-in is the organization's: a member the owner has not approved
    gets nothing, not even names somebody else's search already loaded."""
    from neo.core import connections
    from neo.domain.app_plugins.google_admin import client as google_admin
    monkeypatch.setattr(google_admin, "GoogleAdminClient", _FakeAdmin)
    asked = []
    monkeypatch.setattr(connections, "shared_session_denial",
                        lambda who, app: asked.append((who, app)) or
                        ("ask the owner" if who == "sam@example.com" else None))
    assert api_mod._contacts_directory(_dirs(), "quin", "alex@example.com")
    assert api_mod._contacts_directory(_dirs(), "quin", "sam@example.com") == []
    assert asked == [("alex@example.com", "google_admin"), ("sam@example.com", "google_admin")]
