"""Tests for neo/domain/salesforce.py — flag-gating, SOQL pagination, and the
401 refresh-retry contract.

The Salesforce wrapper is Neo's owned CRM read path (preferred over the
claude.ai MCP, which is frequently absent in a ``claude --print``
subprocess). These tests pin the contract the prompt-side teaching depends
on:

  - flag-gating refuses cleanly when the operator hasn't authorized access
  - a token JSON with no instance_url is rejected (the wrapper can't build
    request URLs without it)
  - query() follows ``nextRecordsUrl`` pagination and returns a flat list
  - a 401 triggers exactly one refresh + retry, persists the rotated token,
    and (when refresh is impossible) surfaces SalesforceAuthError
  - search() wraps a bare term in a SOSL FIND clause
"""
from __future__ import annotations

import json
import sys
import urllib.error
from io import BytesIO
from pathlib import Path

import pytest


from neo.domain import salesforce  # noqa: E402


# ---- Stubbed transport ------------------------------------------------------


class FakeResponse:
    def __init__(self, payload):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def make_cfg(tmp_path=None) -> salesforce.SalesforceConfig:
    return salesforce.SalesforceConfig(
        access_token="00Dxx!AQtest",
        instance_url="https://exampleco.my.salesforce.com",
        refresh_token="5Aeprefresh",
        api_version="v60.0",
        token_path=(tmp_path / "salesforce_token.json") if tmp_path else None,
    )


def _http_error(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://x", code=code, msg="err", hdrs=None,
        fp=BytesIO(body.encode()),
    )


# ---- Flag-gating ------------------------------------------------------------


def test_load_raises_when_flag_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("SALESFORCE_FLAG_PATH", str(tmp_path / "nope.flag"))
    monkeypatch.setenv("SALESFORCE_TOKEN_PATH", str(tmp_path / "t.json"))
    with pytest.raises(salesforce.SalesforceDisabled, match="flag missing"):
        salesforce.SalesforceConfig.load()


def test_load_raises_when_token_missing(tmp_path, monkeypatch):
    flag = tmp_path / "salesforce_enabled.flag"
    flag.touch()
    monkeypatch.setenv("SALESFORCE_FLAG_PATH", str(flag))
    monkeypatch.setenv("SALESFORCE_TOKEN_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(salesforce.SalesforceDisabled, match="token.json missing"):
        salesforce.SalesforceConfig.load()


def test_load_rejects_token_without_instance_url(tmp_path, monkeypatch):
    flag = tmp_path / "salesforce_enabled.flag"
    flag.touch()
    tok = tmp_path / "salesforce_token.json"
    tok.write_text(json.dumps({"access_token": "at"}))  # no instance_url
    monkeypatch.setenv("SALESFORCE_FLAG_PATH", str(flag))
    monkeypatch.setenv("SALESFORCE_TOKEN_PATH", str(tok))
    with pytest.raises(salesforce.SalesforceDisabled, match="instance_url"):
        salesforce.SalesforceConfig.load()


def test_load_happy_path(tmp_path, monkeypatch):
    flag = tmp_path / "salesforce_enabled.flag"
    flag.touch()
    tok = tmp_path / "salesforce_token.json"
    tok.write_text(json.dumps({
        "access_token": "at", "instance_url": "https://x.my.salesforce.com/",
        "refresh_token": "rt",
    }))
    monkeypatch.setenv("SALESFORCE_FLAG_PATH", str(flag))
    monkeypatch.setenv("SALESFORCE_TOKEN_PATH", str(tok))
    cfg = salesforce.SalesforceConfig.load()
    assert cfg.access_token == "at"
    # trailing slash is normalized off so URL building doesn't double up
    assert cfg.instance_url == "https://x.my.salesforce.com"
    assert cfg.refresh_token == "rt"
    assert cfg.api_version == "v60.0"


# ---- Request URL shape ------------------------------------------------------


def test_api_base_builds_data_api_url():
    c = salesforce.SalesforceClient(make_cfg())
    assert c.api_base == (
        "https://exampleco.my.salesforce.com/services/data/v60.0"
    )


# ---- SOQL pagination --------------------------------------------------------


def test_query_follows_next_records_url(monkeypatch):
    c = salesforce.SalesforceClient(make_cfg())
    calls: list[str] = []

    def fake_get_absolute(url):
        calls.append(url)
        if "nextRecordsUrl" not in "".join(calls[:-1]) and "query?" in url:
            return {
                "done": False,
                "records": [{"Id": "1"}, {"Id": "2"}],
                "nextRecordsUrl": "/services/data/v60.0/query/01g-200",
            }
        return {"done": True, "records": [{"Id": "3"}]}

    monkeypatch.setattr(c, "get_absolute", fake_get_absolute)
    recs = salesforce.query("SELECT Id FROM Account", client=c)
    assert [r["Id"] for r in recs] == ["1", "2", "3"]
    # first call is the /query?q=..., second follows the relative nextRecordsUrl
    assert "query?q=" in calls[0]
    assert calls[1].endswith("/services/data/v60.0/query/01g-200")


def test_query_raises_when_cap_exceeded(monkeypatch):
    c = salesforce.SalesforceClient(make_cfg())

    def fake_get_absolute(url):
        # An endless stream — never "done".
        return {
            "done": False,
            "records": [{"Id": "x"}] * 10,
            "nextRecordsUrl": "/services/data/v60.0/query/next",
        }

    monkeypatch.setattr(c, "get_absolute", fake_get_absolute)
    with pytest.raises(RuntimeError, match="exceeded"):
        salesforce.query("SELECT Id FROM Account", client=c, max_records=25)


# ---- 401 refresh-retry ------------------------------------------------------


def test_get_absolute_refreshes_on_401_then_retries(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    # seed the on-disk token so _persist_refreshed_token has something to rewrite
    cfg.token_path.write_text(json.dumps({
        "access_token": "old", "instance_url": cfg.instance_url,
        "refresh_token": cfg.refresh_token,
    }))
    c = salesforce.SalesforceClient(cfg)

    state = {"first": True}

    def fake_do_get(url):
        if state["first"]:
            state["first"] = False
            raise _http_error(401, '[{"errorCode":"INVALID_SESSION_ID"}]')
        return {"done": True, "records": [{"Id": "ok"}]}

    def fake_refresh(config):
        config.access_token = "fresh"
        return True

    monkeypatch.setattr(c, "_do_get", fake_do_get)
    monkeypatch.setattr(salesforce, "refresh_token", fake_refresh)

    out = c.get_absolute(f"{cfg.instance_url}/services/data/v60.0/query?q=x")
    assert out["records"][0]["Id"] == "ok"
    assert cfg.access_token == "fresh"


def test_get_absolute_raises_auth_error_when_refresh_impossible(monkeypatch):
    cfg = make_cfg()
    cfg.refresh_token = None  # nothing to refresh with
    c = salesforce.SalesforceClient(cfg)

    def fake_do_get(url):
        raise _http_error(401, "expired")

    monkeypatch.setattr(c, "_do_get", fake_do_get)
    # real refresh_token returns False (no refresh_token) → surfaces auth error
    with pytest.raises(salesforce.SalesforceAuthError, match="reconnect"):
        c.get_absolute(f"{cfg.instance_url}/services/data/v60.0/query?q=x")


def test_refresh_persists_rotated_access_token(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.token_path.write_text(json.dumps({
        "access_token": cfg.access_token, "instance_url": cfg.instance_url,
        "refresh_token": cfg.refresh_token,
    }))
    client_cfg = tmp_path / "salesforce_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "cid", "client_secret": "csec",
    }))
    monkeypatch.setenv("SALESFORCE_OAUTH_CLIENT_PATH", str(client_cfg))

    def fake_urlopen(req, timeout=20):
        return FakeResponse({
            "access_token": "brand-new",
            "instance_url": "https://moved.my.salesforce.com",
        })

    monkeypatch.setattr(salesforce.net_reach, "urlopen", fake_urlopen)
    assert salesforce.refresh_token(cfg) is True
    assert cfg.access_token == "brand-new"
    # a moved instance_url is persisted + reflected on the live cfg
    assert cfg.instance_url == "https://moved.my.salesforce.com"
    persisted = json.loads(cfg.token_path.read_text())
    assert persisted["access_token"] == "brand-new"
    assert persisted["instance_url"] == "https://moved.my.salesforce.com"
    # none came back with the answer → the original stays
    assert persisted["refresh_token"] == "5Aeprefresh"


def test_refresh_returns_false_without_client_config(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    monkeypatch.setenv(
        "SALESFORCE_OAUTH_CLIENT_PATH", str(tmp_path / "absent.json")
    )
    assert salesforce.refresh_token(cfg) is False


# ---- SOSL search ------------------------------------------------------------


def test_search_wraps_bare_term_in_find_clause(monkeypatch):
    c = salesforce.SalesforceClient(make_cfg())
    captured = {}

    def fake_get(path, **params):
        captured["path"] = path
        captured["q"] = params.get("q")
        return {"searchRecords": [{"Id": "a"}]}

    monkeypatch.setattr(c, "get", fake_get)
    recs = salesforce.search("Acme", client=c)
    assert recs == [{"Id": "a"}]
    assert captured["path"] == "/search"
    assert captured["q"].startswith("FIND {Acme}")


def test_search_passes_through_full_sosl(monkeypatch):
    c = salesforce.SalesforceClient(make_cfg())
    captured = {}

    def fake_get(path, **params):
        captured["q"] = params.get("q")
        return {"searchRecords": []}

    monkeypatch.setattr(c, "get", fake_get)
    salesforce.search("FIND {x} RETURNING Account(Id)", client=c)
    assert captured["q"] == "FIND {x} RETURNING Account(Id)"


# ---- Renewal: the new refresh token, and two at once ------------------------


@pytest.fixture
def org(monkeypatch, tmp_path):
    """A Salesforce that gives a new refresh token each time and refuses a used
    one, with a stored connection. ``org.posts`` is every renewal asked for."""
    import threading
    import types
    from urllib.parse import parse_qsl
    client_cfg = tmp_path / "salesforce_oauth_client.json"
    client_cfg.write_text(json.dumps({"client_id": "cid", "client_secret": "csec"}))
    tok, flag = tmp_path / "salesforce_token.json", tmp_path / "salesforce_enabled.flag"
    flag.touch()
    monkeypatch.setenv("SALESFORCE_OAUTH_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv("SALESFORCE_TOKEN_PATH", str(tok))
    monkeypatch.setenv("SALESFORCE_FLAG_PATH", str(flag))
    o = types.SimpleNamespace(posts=[], urls=[], live="RT0", tok=tok, client_cfg=client_cfg,
                              rotate=True, slow=0.0, before_answer=lambda: None)
    o.read = lambda: json.loads(tok.read_text())
    guard = threading.Lock()

    def store(**kw):
        tok.write_text(json.dumps({
            "access_token": "AT0", "refresh_token": "RT0", "api_version": "v60.0",
            "instance_url": "https://exampleco.my.salesforce.com",
            "id": "https://login.salesforce.com/id/1", "issued_at": 1, **kw}))
        tok.chmod(0o640)

    def fake_urlopen(req, timeout=20):
        import time
        form = dict(parse_qsl(req.data.decode()))
        with guard:
            o.posts.append(form["refresh_token"])
            o.urls.append(req.full_url)
            if form["refresh_token"] != o.live:
                raise _http_error(400, '{"error":"invalid_grant"}')
            n = len(o.posts)
            if o.rotate:
                o.live = f"RT{n}"
        time.sleep(o.slow)
        o.before_answer()
        return FakeResponse({"access_token": f"AT{n}",
                             **({"refresh_token": f"RT{n}"} if o.rotate else {})})

    monkeypatch.setattr(salesforce.net_reach, "urlopen", fake_urlopen)
    o.store = store
    store()
    return o


def test_the_new_refresh_token_is_saved_and_used_next(org):
    cfg = salesforce.SalesforceConfig.load()
    assert salesforce.refresh_token(cfg) is True
    assert (cfg.access_token, cfg.refresh_token) == ("AT1", "RT1")
    got = org.read()
    assert (got["access_token"], got["refresh_token"]) == ("AT1", "RT1")
    assert got["id"] and got["api_version"] == "v60.0"      # the rest is kept
    assert salesforce.refresh_token(salesforce.SalesforceConfig.load()) is True
    assert org.posts == ["RT0", "RT1"] and org.read()["refresh_token"] == "RT2"


def test_without_a_new_refresh_token_the_old_one_stays(org):
    org.rotate = False
    assert salesforce.refresh_token(salesforce.SalesforceConfig.load()) is True
    assert org.read()["refresh_token"] == "RT0"


def test_the_file_is_replaced_whole_and_keeps_its_permissions(org):
    inode = org.tok.stat().st_ino
    assert salesforce.refresh_token(salesforce.SalesforceConfig.load()) is True
    st = org.tok.stat()
    assert st.st_mode & 0o777 == 0o640 and st.st_ino != inode
    assert not list(org.tok.parent.glob("*.tmp")) + list(org.tok.parent.glob(".*.tmp"))


def test_two_at_once_make_one_call_and_share_its_result(org):
    from concurrent.futures import ThreadPoolExecutor
    org.slow = 0.3
    cfgs = [salesforce.SalesforceConfig.load() for _ in range(6)]
    with ThreadPoolExecutor(6) as ex:
        assert list(ex.map(salesforce.refresh_token, cfgs)) == [True] * 6
    assert org.posts == ["RT0"]
    assert {(c.access_token, c.refresh_token) for c in cfgs} == {("AT1", "RT1")}


def test_two_processes_at_once_make_one_call(org):
    """Neo's web and session services are separate processes."""
    import os
    org.slow = 0.5
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                                # the other process
        ok = b"0"
        try:
            ok = b"1" if salesforce.refresh_token(salesforce.SalesforceConfig.load()) else b"0"
            os.write(w, ok + str(len(org.posts)).encode())
        finally:
            os._exit(0)
    mine = salesforce.SalesforceConfig.load()
    assert salesforce.refresh_token(mine) is True
    os.waitpid(pid, 0)
    theirs = os.read(r, 8).decode()
    os.close(r), os.close(w)
    assert theirs[0] == "1" and int(theirs[1:]) + len(org.posts) == 1
    assert org.read()["refresh_token"] == "RT1" and mine.refresh_token == "RT1"


def test_the_services_own_renewal_shares_a_result_moments_old(org):
    """It opens the file afresh, so it may already hold the first one's result."""
    renew = salesforce.SERVICE_API.renew
    assert renew("alex@example.com", None) is True
    assert renew("alex@example.com", None) is True
    assert org.posts == ["RT0"]
    org.store(access_token="AT1", refresh_token="RT1", issued_at=1)      # long ago
    assert renew("alex@example.com", None) is True
    assert org.posts == ["RT0", "RT1"]


def test_a_save_that_fails_is_a_failure(org, monkeypatch):
    from neo.domain import app_auth

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(app_auth.os, "replace", full)
    cfg = salesforce.SalesforceConfig.load()
    assert salesforce.refresh_token(cfg) is False
    assert cfg.access_token == "AT0" and org.read()["refresh_token"] == "RT0"
    c = salesforce.SalesforceClient(cfg)
    monkeypatch.setattr(c, "_do_get", lambda url: (_ for _ in ()).throw(_http_error(401)))
    with pytest.raises(salesforce.SalesforceAuthError):
        c.get("/limits")


def test_a_renewal_that_cannot_get_the_lock_does_not_send_the_token(org, monkeypatch):
    from neo.domain import app_auth
    monkeypatch.setattr(app_auth, "RENEW_WAIT_S", 0.1)
    cfg = salesforce.SalesforceConfig.load()
    with app_auth._SingleFlight(org.tok, 1):
        import threading
        got = []
        t = threading.Thread(target=lambda: got.append(salesforce.refresh_token(cfg)))
        t.start(); t.join(5)
    assert got == [False] and org.posts == []


def test_disconnected_during_a_renewal_stays_disconnected(org):
    org.before_answer = org.tok.unlink
    assert salesforce.refresh_token(salesforce.SalesforceConfig.load()) is False
    assert not org.tok.exists()


def test_connected_again_during_a_renewal_keeps_the_new_sign_in(org):
    org.before_answer = lambda: org.store(access_token="NEW", refresh_token="NEW-RT")
    cfg = salesforce.SalesforceConfig.load()
    assert salesforce.refresh_token(cfg) is True
    assert cfg.access_token == "NEW" and org.read()["refresh_token"] == "NEW-RT"


def test_a_stale_client_renews_when_the_shared_result_ran_out_too(org, monkeypatch):
    cfg = salesforce.SalesforceConfig.load()
    org.store(access_token="AT-LATER", refresh_token="RT0")
    c = salesforce.SalesforceClient(cfg)
    seen = []

    def do_get(url):
        seen.append(cfg.access_token)
        if cfg.access_token != "AT1":
            raise _http_error(401)
        return {"ok": True}

    monkeypatch.setattr(c, "_do_get", do_get)
    assert c.get("/limits") == {"ok": True}
    assert seen == ["AT0", "AT-LATER", "AT1"] and org.posts == ["RT0"]


def test_a_renewal_goes_to_the_orgs_own_sign_in_host(org):
    org.client_cfg.write_text(json.dumps({
        "client_id": "cid", "client_secret": "csec",
        "login_base": "https://acme--dev.sandbox.my.salesforce.com/"}))
    assert salesforce.refresh_token(salesforce.SalesforceConfig.load()) is True
    assert org.urls == ["https://acme--dev.sandbox.my.salesforce.com/services/oauth2/token"]


def test_no_token_is_logged(org, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    cfg = salesforce.SalesforceConfig.load()
    salesforce.refresh_token(cfg)
    org.live = "gone"
    salesforce.refresh_token(cfg)
    assert not any(x in caplog.text for x in ("RT0", "RT1", "AT0", "AT1", "csec"))
