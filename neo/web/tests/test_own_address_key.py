"""An app every customer runs at an address of their own (own_address): the
person types the address beside the key, and both are checked together."""
import json
import os
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections, integrations_registry as reg  # noqa: E402
from neo.domain import app_client, app_sends, org_apps  # noqa: E402

try:
    from neo.core import public_http  # noqa: E402
except ImportError:                     # before the fix: the tests fail, not the file
    public_http = None

SUPER, MEMBER = "alex@example.com", "sam.member@example.com"
KEY = "key-for-tests"


@pytest.fixture
def creds(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(connections, "_primary", lambda: SUPER)
    return tmp_path


@pytest.fixture
def service(monkeypatch):
    """The stand-in service: answers like the real one to the right key only."""
    calls = []

    def answer(method, url, headers, body=None, *, timeout=20):
        calls.append((method, url, headers))
        if {k.lower(): v for k, v in headers.items()}.get("x-api-key") != KEY:
            return 401, b"Unauthenticated"
        return 200, b'{"id": 1}'
    if public_http:
        monkeypatch.setattr(public_http, "request", answer)
    return calls


def _saved(creds, who=None):
    base = creds if who is None else creds / "users" / who
    return json.loads((base / "metabase_token.json").read_text())


def test_a_key_and_an_address_connect_the_app(creds, service):
    row = reg.get_integration("metabase")
    assert reg.status_for(row, SUPER)["needs_address"] is True
    out = reg.rotate_api_key(row, KEY, SUPER, "stats.example.com/")
    assert out["status"] == "connected" and out["address"] == "https://stats.example.com"
    assert _saved(creds)["base_url"] == "https://stats.example.com"
    assert service[0][1] == "https://stats.example.com/api/user/current"
    # The wrapper that uses the connection reads the same names.
    from neo.domain.app_plugins.metabase import client as metabase
    cfg = metabase.MetabaseConfig.load(user=SUPER)
    assert (cfg.base_url, cfg.api_key) == ("https://stats.example.com", KEY)
    # A new key alone keeps the address.
    reg.rotate_api_key(row, KEY, SUPER)
    assert _saved(creds)["base_url"] == "https://stats.example.com"


def test_a_member_connects_their_own(creds, service):
    reg.rotate_api_key(reg.get_integration("metabase"), KEY, MEMBER, "https://mine.example.com")
    assert _saved(creds, MEMBER)["base_url"] == "https://mine.example.com"
    assert not (creds / "metabase_token.json").exists()


def test_a_wrong_key_or_no_address_saves_nothing(creds, service):
    row = reg.get_integration("metabase")
    with pytest.raises(reg.KeyRotationError, match="refused this key"):
        reg.rotate_api_key(row, "wrong", SUPER, "https://stats.example.com")
    with pytest.raises(reg.KeyRotationError, match="web address"):
        reg.rotate_api_key(row, KEY, SUPER)
    assert not (creds / "metabase_token.json").exists()


def test_a_website_that_says_yes_to_everything_is_no_proof(creds, monkeypatch):
    monkeypatch.setattr(public_http, "request", lambda *a, **k: (200, b"<html>secret page</html>"))
    with pytest.raises(reg.KeyRotationError) as e:
        reg.rotate_api_key(reg.get_integration("metabase"), KEY, SUPER, "https://www.example.com")
    assert "Check the address" in str(e.value) and "secret page" not in str(e.value)


@pytest.mark.parametrize("address", [
    "http://stats.example.com", "https://10.0.0.5", "https://127.0.0.1", "https://localhost",
    "https://[::1]", "https://stats.example.com:8443", "https://a:b@stats.example.com",
    "https://db.internal", "https://stats.example.com/?x=1", "https://stats.example.com/#x",
    "file:///etc/passwd"])
def test_an_address_inside_the_network_is_refused(creds, service, address):
    with pytest.raises(reg.KeyRotationError):
        reg.rotate_api_key(reg.get_integration("metabase"), KEY, SUPER, address)
    assert service == [] and not (creds / "metabase_token.json").exists()


@pytest.mark.parametrize("ips", [["10.0.0.5"], ["169.254.169.254"], ["93.184.216.34", "127.0.0.1"],
                                 ["::ffff:10.0.0.5"], ["2002:0a00:0005::1"], ["64:ff9b::a00:5"], []])
def test_a_name_that_leads_inside_is_refused_at_the_call(creds, monkeypatch, ips):
    monkeypatch.setattr(public_http, "_resolve", lambda h, p: ips)
    monkeypatch.setattr(public_http.socket, "create_connection",
                        lambda *a, **k: pytest.fail("it dialled"))
    with pytest.raises(OSError):
        public_http.request("GET", "https://stats.example.com/", {})
    with pytest.raises(reg.KeyRotationError, match="couldn't reach"):
        reg.rotate_api_key(reg.get_integration("metabase"), KEY, SUPER, "https://stats.example.com")


def test_the_checked_answer_is_the_one_dialled(monkeypatch):
    seen, dialled = iter([["93.184.216.34"], ["127.0.0.1"]]), []
    monkeypatch.setattr(public_http, "_resolve", lambda h, p: next(seen))

    def dial(where, *a, **k):
        dialled.append(where)
        raise OSError("stop here")
    monkeypatch.setattr(public_http.socket, "create_connection", dial)
    with pytest.raises(urllib.error.URLError):
        public_http.request("GET", "https://stats.example.com/", {})
    assert dialled == [("93.184.216.34", 443)]


def test_every_later_call_stays_public_too(creds, service, monkeypatch):
    reg.rotate_api_key(reg.get_integration("metabase"), KEY, SUPER, "https://stats.example.com")
    api = app_sends._api("metabase")
    session = api.open(SUPER, None)
    assert session.public_only
    monkeypatch.setattr(app_sends, "_http", lambda *a: pytest.fail("the open road"))
    call = app_sends._call_of({"slug": "metabase", "path": "/api/database"})
    assert app_sends._do(session, call)["status"] == 200


def test_an_address_written_on_the_server_by_hand_keeps_working(creds, monkeypatch):
    (creds / "metabase_token.json").write_text(json.dumps(
        {"api_key": "old", "base_url": "http://10.0.0.5:3000"}))
    (creds / "metabase_enabled.flag").touch()
    monkeypatch.setattr(reg, "_http_get_with_auth", lambda url, headers: (200, "{}"))
    reg.rotate_api_key(reg.get_integration("metabase"), KEY, SUPER)
    assert _saved(creds)["base_url"] == "http://10.0.0.5:3000"
    assert not app_sends._api("metabase").open(SUPER, None).public_only


def test_a_record_can_ask_for_an_address(creds, service, monkeypatch):
    spec = {"slug": "own_server_app", "display_name": "Own Server", "kind": "api_key",
            "identity_mode": "split", "own_address": True, "validate_endpoint": "/me",
            "auth_header_style": "x_api_key", "token_file": "own_server_app_token.json"}
    assert org_apps.validate_spec(spec) == []
    assert org_apps.validate_spec({**spec, "api_base_url": "https://api.example.com"})
    assert org_apps.validate_spec({k: v for k, v in spec.items() if k != "validate_endpoint"})
    assert org_apps.validate_spec({**spec, "own_address": "yes"})
    row = org_apps.spec_to_integration(spec)
    monkeypatch.setattr(reg, "get_integration", lambda slug, viewer=None: row)
    (creds / "own_server_app_token.json").write_text(json.dumps(
        {"api_key": KEY, "base_url": "https://mine.example.com", "public_address": True}))
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: connections.CredentialGrant(
        slug="own_server_app", requester=SUPER, owner=SUPER, mode="split", source="own",
        token_path=creds / "own_server_app_token.json"))
    c = app_client.AppClient.for_person(SUPER, "own_server_app")
    assert c.get("/x") == {"id": 1}
    assert service[-1][1] == "https://mine.example.com/x"


@pytest.mark.parametrize("login", [{"api_key": KEY}, {"username": "u", "password": "p"}])
def test_calls_from_the_servers_own_jobs_stay_on_the_public_internet(creds, monkeypatch, login):
    """Outside a task there is no service in between: the client itself checks."""
    from neo.domain.app_plugins.metabase import client as metabase
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    opened = []

    def plain(req, timeout=None):
        opened.append(req.full_url)
        raise AssertionError("went out without the check")
    monkeypatch.setattr(metabase.urllib.request, "urlopen", plain)
    if public_http:
        monkeypatch.setattr(public_http, "_resolve", lambda host, port: ["10.0.0.5"])
    c = metabase.MetabaseClient(metabase.MetabaseConfig(
        base_url="https://stats.example.com", public_only=True, **login))
    with pytest.raises(OSError, match="not a public address"):
        c.list_databases()
    assert opened == []


def test_a_checked_call_reads_answers_and_errors_as_before(monkeypatch):
    from neo.domain.app_plugins.metabase import client as metabase
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    c = metabase.MetabaseClient(metabase.MetabaseConfig(
        base_url="https://stats.example.com", public_only=True, username="u", password="p"))
    answers = {"/api/session": (200, b'{"id": "s1"}'), "/api/database": (200, b'{"data": [{"id": 7}]}'),
               "/api/card/1": (401, b"no"), "/api/card/2": (302, b""), "/api/card/3": (500, b"oops"),
               "/api/card/4": (200, b"1" * (public_http.MAX_ANSWER + 1))}
    seen = []

    def answer(method, url, headers, body=None, *, timeout=20):
        seen.append(headers.get("X-Metabase-Session"))
        return answers[url.removeprefix("https://stats.example.com")]
    monkeypatch.setattr(public_http, "request", answer)
    assert c.list_databases() == [{"id": 7}] and seen == [None, "s1"]
    with pytest.raises(metabase.MetabaseAuthError):
        c.get_card(1)
    for card, code in ((2, 302), (3, 500)):
        with pytest.raises(urllib.error.HTTPError) as e:
            c.get_card(card)
        assert e.value.code == code
    with pytest.raises(metabase.MetabaseTooLarge):
        c.get_card(4)
