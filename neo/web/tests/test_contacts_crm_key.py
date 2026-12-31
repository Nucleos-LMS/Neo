"""The contact card reads the key the Apps page saves, for whoever may use it."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections, integrations_registry as reg  # noqa: E402
from neo.domain.app_plugins.hubspot import contacts as crm  # noqa: E402
from neo.domain.app_plugins.linkedin_browser import contacts as linkedin  # noqa: E402
from neo.web.routes import contacts  # noqa: E402

SUPER, MEMBER, GUEST = "alex@example.com", "sam@example.com", "gina@example.com"


@pytest.fixture
def creds(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(contacts, "CREDS", tmp_path)
    monkeypatch.setattr(connections, "_primary", lambda: SUPER)
    monkeypatch.setattr(connections, "_known_principal", lambda p: True)
    monkeypatch.setattr(connections, "_user_role",
                        lambda p: "guest" if p == GUEST else "member")
    contacts._CACHE.clear()
    return tmp_path


@pytest.fixture
def used(monkeypatch):
    """Which key each call to the CRM carried."""
    keys = []

    def api(method, path, key, body=None):
        keys.append(key)
        return {"results": [{"id": "1", "properties": {"firstname": "Pat"}}]}
    monkeypatch.setattr(crm, "_api", api)
    return keys


def _policy(monkeypatch, value):
    monkeypatch.setattr(connections, "_sharing_policy", lambda app: value)


def _look(viewer):
    out = contacts._sources()["hubspot"]["lookup"]("pat@example.com", "Pat", viewer)
    assert contacts._sources()["hubspot"]["connected"](viewer) is (out["status"] != "disconnected")
    return out["status"]


def test_the_key_the_apps_page_saves_is_the_one_used(creds, used, monkeypatch):
    row = reg.get_integration("hubspot")
    monkeypatch.setattr(reg, "_http_get_with_auth", lambda url, headers: (200, "{}"))
    reg.rotate_api_key(row, "from-the-page", SUPER)
    assert _look(SUPER) == "found" and set(used) == {"from-the-page"}


def test_a_key_saved_earlier_keeps_working(creds, used):
    (creds / "hubspot.json").write_text(json.dumps({"access_token": "by-hand"}))
    assert _look(SUPER) == "found" and set(used) == {"by-hand"}


@pytest.mark.parametrize("policy,who,answer", [
    ("org", MEMBER, "found"), ("approve", MEMBER, "disconnected"),
    ("personal", MEMBER, "disconnected"), ("org", GUEST, "disconnected"),
    ("org", "", "disconnected")])
def test_the_shared_key_follows_the_sharing_rule(creds, used, monkeypatch, policy, who, answer):
    (creds / "hubspot.json").write_text(json.dumps({"access_token": "shared"}))
    _policy(monkeypatch, policy)
    assert _look(who) == answer
    linkedin.lookup("pat@example.com", "Pat", who, browser=False)
    assert bool(used) is (answer == "found")


def test_a_member_uses_their_own_key_first(creds, used, monkeypatch):
    (creds / "hubspot.json").write_text(json.dumps({"api_key": "shared"}))
    mine = creds / "users" / MEMBER
    mine.mkdir(parents=True)
    (mine / "hubspot.json").write_text(json.dumps({"api_key": "mine"}))
    _policy(monkeypatch, "personal")
    assert _look(MEMBER) == "found" and set(used) == {"mine"}


def test_a_resolver_error_is_a_no(creds, used, monkeypatch):
    (creds / "hubspot.json").write_text(json.dumps({"access_token": "shared"}))

    def boom(*a, **k):
        raise RuntimeError("database")
    monkeypatch.setattr(connections, "credentials_for", boom)
    assert _look(MEMBER) == "disconnected" and used == []
