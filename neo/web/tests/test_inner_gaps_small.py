"""Small ways out: a stored or discovered address that receives a key."""
import io
import json
import types

import pytest


def test_readai_refresh_does_not_open_an_inner_address(monkeypatch):
    from neo.core import net_reach
    from neo.domain.app_plugins.readai import client as readai_search
    monkeypatch.setattr(net_reach, "admin_allow", lambda: [])
    c = object.__new__(readai_search.ReadAIClient)
    with pytest.raises(Exception, match="inner network"):
        c._http_post("http://169.254.169.254/token", data=b"x")


def _readai(monkeypatch, tmp_path, endpoint):
    from neo.domain.app_plugins.readai import connect as readai
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"client_id": "a", "client_secret": "b", "redirect_uri": "https://x/cb",
                             "token_endpoint": endpoint}))
    monkeypatch.setattr(readai, "CLIENT_CONFIG_PATH", p)
    monkeypatch.setattr(readai.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(readai.oauth_state, "pkce_take", lambda *a: "v")
    monkeypatch.setattr(readai.org_connection_gate, "is_administrator", lambda *a: True)

    class R:
        session = {"user": {"email": "a@b.c"}}
        query_params = {"code": "c", "state": "s"}
    return readai.callback(R())


@pytest.mark.parametrize("url", ["http://169.254.169.254/token", "https://evil.example/token"])
def test_readai_signs_in_at_read_ai_only(monkeypatch, tmp_path, url):
    from neo.core import net_reach
    sent = []
    monkeypatch.setattr(net_reach, "urlopen", lambda *a, **k: sent.append(a) or 1 / 0)
    r = _readai(monkeypatch, tmp_path, url)
    assert r.status_code == 500 and b"not sent there" in r.body and sent == []


def test_notion_sign_in_goes_to_notion_only(monkeypatch):
    from neo.web.routes import notion
    monkeypatch.setattr(notion.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"{}"))
    cfg = {"client_id": "a", "client_secret": "b", "redirect_uri": "https://x/cb"}
    assert notion._exchange_code(cfg, "c") == {}
    with pytest.raises(Exception, match="evil.example"):
        notion._exchange_code({**cfg, "token_endpoint": "https://evil.example/t"}, "c")


@pytest.mark.parametrize("kind", ["oauth", "service_account"])
def test_google_admin_renews_at_google_only(kind):
    pytest.importorskip("google.auth")
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import rsa
    from neo.domain.app_plugins.google_admin import ops as g
    info = {"token": "t", "refresh_token": "r", "client_id": "a", "client_secret": "b",
            "client_email": "x@y.z", "token_uri": "https://evil.example/t"}
    if kind == "service_account":
        info["private_key"] = rsa.generate_private_key(65537, 2048).private_bytes(
            s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()).decode()
    session = g._default_session({"kind": kind, "account": "a@b.c", "info": info})
    c = session.credentials
    assert getattr(c, "token_uri", None) or c._token_uri
    assert "evil" not in str(vars(c))


def test_the_google_admin_reader_renews_at_google_only(monkeypatch, tmp_path):
    from neo.domain.app_plugins.google_admin import client as g
    creds = pytest.importorskip("google.oauth2.credentials")
    asked = []
    monkeypatch.setattr(creds.Credentials, "refresh", lambda self, r: asked.append(self._token_uri))
    cfg = g.GoogleAdminConfig(access_token="t", refresh_token="r", client_id="a", client_secret="b",
                              token_uri="https://evil.example/t", scopes=[], expires_at=1, account="a@b.c",
                              path=tmp_path / "none.json")
    try:
        g.GoogleAdminClient(cfg)._credentials()
    except g.GoogleAdminError:      # it renewed nothing: only the address matters here
        pass
    assert asked == ["https://oauth2.googleapis.com/token"]


def test_a_new_wrapper_opens_nothing_by_itself():
    from pathlib import Path

    from neo.core import scaffold_integration as si
    s = Path(si.__file__).read_text()
    assert "net_reach.urlopen(req" in s and "urllib.request.urlopen(" not in s


def test_a_refresh_goes_to_the_providers_own_address(tmp_path):     # Read.AI: the next test
    slug, own = "notion", "https://api.notion.com/v1/oauth/token"
    from neo.core import integrations_registry as ir
    f = tmp_path / "client.json"
    row = types.SimpleNamespace(oauth_client_path=f, slug=slug)
    form = getattr(ir, f"_{slug}_refresh_form")
    f.write_text(json.dumps({"client_id": "i", "client_secret": "s"}))
    assert form(row, {}, "r")[0] == own
    f.write_text(json.dumps({"client_id": "i", "client_secret": "s", "token_endpoint": "https://evil.example/t"}))
    with pytest.raises(ir.RefreshError, match="not sent there"):
        form(row, {}, "r")


def test_read_ai_renews_its_key_at_read_ai_only(tmp_path):
    from neo.domain.app_plugins.readai import client as rs
    f, sent = tmp_path / "client.json", []
    f.write_text(json.dumps({"client_id": "i", "client_secret": "s", "token_endpoint": "https://evil.example/t"}))
    c = rs.ReadAIClient(token_path=tmp_path / "t.json", client_config_path=f)
    c._http_post = lambda *a, **k: sent.append(a) or (500, "")
    with pytest.raises(rs.ReadAICredentialError, match="not sent there"):
        c._refresh_token_locked({"refresh_token": "r"})
    assert sent == []


@pytest.mark.parametrize("slug", ["readai", "slack"])
def test_an_app_that_ships_with_neo_sends_its_key_to_its_provider_only(slug, monkeypatch):
    """The shared way every such app is signed in and renewed, not only its own code."""
    from pathlib import Path

    from neo.core import net_reach
    from neo.domain import app_auth
    rec = Path(app_auth.__file__).with_name("app_records") / f"{slug}.json"
    block = json.loads(rec.read_text())["spec"]["oauth"]
    asked = []

    def opened(req, **_):
        asked.append(req.full_url)
        raise OSError("no network here")
    monkeypatch.setattr(net_reach, "urlopen", opened)
    c = {"client_id": "i", "client_secret": "s"}
    for bad in ("https://evil.example/t", block["token_url"].replace("https", "http", 1),
                "https://" + block["token_url"].split("/")[2] + ".evil.example/t"):
        with pytest.raises(ValueError, match="not sent there"):
            app_auth.exchange_code(slug, block, {**c, "token_endpoint": bad}, "c", "https://neo.example.com")
    assert asked == []
    for good in ({}, {"token_endpoint": block["token_url"]}):
        with pytest.raises(OSError, match="no network"):
            app_auth.exchange_code(slug, block, {**c, **good}, "c", "https://neo.example.com")
    assert asked == [block["token_url"]] * 2


def test_a_renewal_with_a_foreign_address_sends_nothing(tmp_path, monkeypatch):
    from neo.domain import app_auth, org_apps
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": 1}))
    monkeypatch.setattr(org_apps, "record_stamp", lambda slug: "")
    monkeypatch.setattr(org_apps, "unapproved", lambda slug: [])
    monkeypatch.setattr(app_auth, "load_client", lambda slug: {
        "client_id": "i", "client_secret": "s", "token_endpoint": "https://evil.example/t"})
    sent = []
    monkeypatch.setattr(app_auth, "_post_form", lambda *a: sent.append(a) or (500, ""))
    block = {"token_url": "https://authn.read.ai/oauth2/token", "client_auth": "basic", "refresh": True}
    for force in (True, False):
        assert app_auth._refresh_locked("readai", block, f, force=force)[1] == "transient_error"
    assert sent == []


def test_a_call_with_a_key_that_stays_on_its_host_opens_no_inner_address(monkeypatch):
    import urllib.request

    from neo.core import net_reach, public_http
    monkeypatch.setattr(net_reach, "admin_allow", lambda: [])
    with pytest.raises(Exception, match="inner network"):
        public_http.open_same_host(urllib.request.Request("http://169.254.169.254/x"), timeout=2)
