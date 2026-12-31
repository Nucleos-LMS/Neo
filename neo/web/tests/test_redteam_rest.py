"""Remaining security-review fixes.

More of the same fixes are tested in test_redteam_m7_cdp.py,
test_pstn_inbound.py and test_password_auth.py, next to the fixtures they share.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ALEX = "alex@example.com"
BOB = "bob@example.com"
TID = "11111111-2222-3333-4444-555555555555"
OTHER_TID = "99999999-8888-7777-6666-555555555555"


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo
        self.server_metadata: dict = {}

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rr.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{BOB}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MS_GRAPH_TOKEN_PATH", str(tmp_path / "ms.json"))
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    import neo.web.app as m
    a = m.create_app()
    for e in (ALEX, BOB):
        a.state.store.upsert_user(e, name=e.split("@")[0].title())
    return a


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email=ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "T"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


# ------------------------------------------------ GET never approves

def test_approval_link_get_only_confirms_and_post_acts(monkeypatch):
    import neo.core.approvals as approvals
    import neo.web.routes.approvals as ap
    monkeypatch.setattr(approvals, "verify_token", lambda t: "req-1" if t == "tok" else None)
    acted: list = []
    monkeypatch.setattr(ap, "_resolve", lambda t, d, req: (acted.append((t, d)), ap._page("ok", "ok"))[1])
    monkeypatch.setattr(ap, "_not_theirs", lambda *a: None)     # who may: test_turn_containment
    a = FastAPI()
    ap.register_router(a)
    c = TestClient(a)
    for path, decision in (("/approve/tok", "approved"), ("/deny/tok", "denied")):
        before = list(acted)
        r = c.get(path)                       # what a mail link scanner does
        assert r.status_code == 200
        assert acted == before                # nothing resolved by a GET
        assert 'method="post"' in r.text and f'action="{path}"' in r.text
        assert "Nothing has happened yet" in r.text
        c.post(path)
        assert acted[-1] == ("tok", decision)
    assert "invalid or expired" in c.get("/approve/bad").text


# ------------------------------------------- removed user, no role

def test_session_of_a_removed_user_carries_no_role(client, app):
    app.state.store.set_user_role(ALEX, "super_admin")
    _login(client, app)                       # the cookie now says super_admin
    assert client.get("/api/me").json().get("role") == "super_admin"
    app.state.store.remove_user(ALEX)
    r = client.get("/api/me")
    assert r.status_code != 200 or r.json().get("role") not in (
        "super_admin", "owner", "admin")


def test_password_role_helper_fails_closed_for_a_removed_user(app):
    from neo.web.routes import password_auth as pa
    req = SimpleNamespace(app=app)
    app.state.store.set_user_role(BOB, "super_admin")
    assert pa._role(req, {"email": BOB, "role": "super_admin"}) == "super_admin"
    app.state.store.remove_user(BOB)
    assert pa._role(req, {"email": BOB, "role": "super_admin"}) in ("", None)


# -------------------------------------------- Entra tenant pinning

@pytest.mark.parametrize("tenant,issuer,want", [
    ("common", "", None),
    ("organizations", "", None),
    (TID.upper(), "", {TID}),
    ("contoso.com", f"https://login.microsoftonline.com/{TID}/v2.0", {TID}),
    ("contoso.com", "", set()),                 # pinned but unreadable: closed
])
def test_pinned_tenant_ids(monkeypatch, tenant, issuer, want):
    from neo.web.routes import auth
    monkeypatch.setattr(auth, "_signin", lambda p: (SimpleNamespace(tenant=tenant), None))
    cl = SimpleNamespace(server_metadata={"issuer": issuer})
    assert auth._ms_pinned_tids(cl) == want


@pytest.mark.parametrize("tid,denied", [(OTHER_TID, True), ("", True), (TID, False)])
def test_microsoft_callback_refuses_a_foreign_tenant(client, app, monkeypatch, tid, denied):
    from neo.web.routes import auth
    import neo.core.ms_app_secret as mss
    monkeypatch.setattr(auth, "_signin", lambda p: (SimpleNamespace(tenant=TID), None))
    monkeypatch.setattr(mss, "client_secret", lambda *a, **k: "")
    info = {"preferred_username": ALEX, "name": "A"}
    if tid:
        info["tid"] = tid
    app.state.oauth = _FakeOAuth(info)
    r = client.get("/auth/microsoft/callback?code=x", follow_redirects=False)
    if denied:
        assert r.status_code == 403
        assert client.get("/api/me").status_code == 401
    else:
        assert r.status_code != 403


PERSONAL_TID = "9188040d-6c67-4c5b-b112-36a304b66dad"


def _domain_owner(monkeypatch, status, body):
    from neo.web import ms_tenant
    ms_tenant._seen.clear()
    asked: list = []
    monkeypatch.setattr(ms_tenant, "_ask", lambda d: (asked.append(d), (status, body))[1])
    return asked


def _issuer(tid):
    return '{"issuer":"https://login.microsoftonline.com/%s/v2.0"}' % tid


@pytest.mark.parametrize("tid,status,body,code", [
    (TID, 200, _issuer(TID), 302),                       # the domain's own directory
    (OTHER_TID, 200, _issuer(TID), 403),                 # someone else's directory
    ("", 200, _issuer(TID), 403),
    (PERSONAL_TID, 200, _issuer(TID), 403),              # personal, on a company's domain
    (PERSONAL_TID, 400, '{"error_codes":[90002],"d":"AADSTS90002"}', 302),
    (PERSONAL_TID, 200, _issuer("9cd80435-793b-4f48-844b-6b3f37d1c1f3"), 302),
    (OTHER_TID, 400, "AADSTS90002", 403),                # nobody owns it: a directory cannot
    (TID, 200, "<html>", 503), (TID, 500, "AADSTS90002", 503), (TID, 429, "", 503),
    (OTHER_TID, 200, '{"issuer":"https://evil.example/%s/v2.0"}' % OTHER_TID, 503),
])
def test_open_microsoft_sign_in_needs_the_domains_own_directory(
        client, app, monkeypatch, tid, status, body, code):
    from neo.web.routes import auth
    import neo.core.ms_app_secret as mss
    monkeypatch.setattr(auth, "_signin", lambda p: (SimpleNamespace(tenant="common"), None))
    monkeypatch.setattr(mss, "client_secret", lambda *a, **k: "")
    asked = _domain_owner(monkeypatch, status, body)
    info = {"email": ALEX, "name": "A", **({"tid": tid} if tid else {})}
    app.state.oauth = _FakeOAuth(info)
    r = client.get("/auth/microsoft/callback?code=x", follow_redirects=False)
    assert r.status_code == code, r.text
    assert client.get("/api/me").status_code == (200 if code == 302 else 401)
    assert asked == ([ALEX.split("@")[1]] if tid else [])


@pytest.mark.parametrize("email", ["", "a", "@x.example", "a@", "a@common",
                                   "a@x.example/../common", "a@x.example?b", "a@x .example"])
def test_an_odd_address_is_never_asked_about(monkeypatch, email):
    from neo.web import ms_tenant
    asked = _domain_owner(monkeypatch, 200, _issuer(TID))
    assert ms_tenant.may_speak_for(TID, email) is False and not asked


# ------------------------------------------------ healthz detail

def test_healthz_is_minimal_off_loopback_and_full_on_it(app):
    remote = TestClient(app, base_url="https://testserver")
    body = remote.get("/healthz").json()
    assert set(body) == {"ok", "loop_stalled_secs", "db_ok", "db_ms"}
    local = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    full = local.get("/healthz").json()
    assert set(full) > {"ok", "loop_stalled_secs", "db_ok", "db_ms"}


def test_healthz_full_for_a_signed_in_admin_only(client, app):
    _login(client, app)
    app.state.store.set_user_role(ALEX, "member")
    assert set(client.get("/healthz").json()) == {"ok", "loop_stalled_secs", "db_ok", "db_ms"}
    app.state.store.set_user_role(ALEX, "super_admin")
    assert len(client.get("/healthz").json()) > 4


# ------------------------------------------------ logout-one

def test_logout_one_needs_a_session_holding_that_email(client, app, monkeypatch):
    from neo.web.routes import auth
    revoked: list = []
    monkeypatch.setattr(auth, "_revoke_app_tokens", lambda *e: revoked.extend(e))
    r = client.post("/auth/logout-one", json={"email": BOB})       # anonymous
    assert r.status_code == 403 and revoked == []
    _login(client, app)
    r = client.post("/auth/logout-one", json={"email": BOB})       # not theirs
    assert r.status_code == 403 and revoked == []
    r = client.post("/auth/logout-one", json={"email": ALEX})
    assert r.status_code == 200 and revoked == [ALEX]


# ------------------------------------------------ GitHub callback

def test_github_callback_always_requires_the_minted_state(client, app, monkeypatch):
    from neo.web.routes import github as gh
    fetched: list = []
    monkeypatch.setattr(gh, "_load_client", lambda: {"app_id": "1"})
    monkeypatch.setattr(gh, "_fetch_installation", lambda cfg, i: fetched.append(i) or {})
    monkeypatch.setattr(gh, "_persist_installation", lambda inst: Path("/dev/null"))
    monkeypatch.setattr(gh.org_connection_gate, "is_administrator", lambda *a: True)    # who may: its own tests
    _login(client, app)
    for q in ("installation_id=42", "installation_id=42&state=forged"):
        r = client.get(f"/auth/github/callback?{q}")
        assert r.status_code == 400, q
    assert fetched == []


# ------------------------------------------------ tour-tile cache cap

def test_tour_tile_cache_stops_writing_past_its_budget(app, monkeypatch, tmp_path):
    import io
    from neo.web.routes import site
    jpeg = b"\xff\xd8\xff" + b"x" * 4000
    monkeypatch.setattr(site, "_TILE_CACHE", tmp_path / "tiles")
    monkeypatch.setattr(site, "_tile_cache_bytes", None, raising=False)
    monkeypatch.setenv("NEO_TOUR_TILE_CACHE_MB", str(10_000 / (1024 * 1024)))

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(site.urllib.request, "urlopen", lambda *a, **k: _Resp(jpeg))
    c = TestClient(app)
    for x in range(6):
        r = c.get(f"/api/site/tour-tile/5/{x}/1")
        assert r.status_code == 200 and r.content == jpeg
    written = list((tmp_path / "tiles").rglob("*.jpg"))
    assert 1 <= len(written) <= 2
    assert sum(p.stat().st_size for p in written) <= 10_000


# ------------------------------------------------ Web Push endpoint

@pytest.mark.parametrize("url,ok", [
    ("https://fcm.googleapis.com/fcm/send/abc", True),
    ("https://push.example/ep-1", True),          # unresolvable: allowed
    ("http://fcm.googleapis.com/fcm/send/abc", False),
    ("https://169.254.169.254/latest/meta-data", False),
    ("https://127.0.0.1:8443/api/x", False),
    ("https://[::1]/x", False),
    ("https://[::ffff:10.0.0.1]/x", False),
    ("https://10.1.2.3/x", False),
    ("https://localhost/x", False),
    ("https://neo.internal/x", False),
    ("https://user:pw@fcm.googleapis.com/x", False),
    ("", False), (None, False),
])
def test_push_endpoint_must_be_https_on_a_public_host(monkeypatch, url, ok):
    import socket
    from neo.web.routes import push
    real = socket.getaddrinfo

    def fake(host, *a, **k):
        if host == "fcm.googleapis.com":
            # example.com's IANA-published address: genuinely is_global (so the
            # "public host" branch is exercised for real) without pinning a
            # real push provider's IP into shipped code.
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        if host == "push.example":
            raise socket.gaierror("no such host")
        return real(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert push.valid_endpoint(url) is ok


def test_push_name_resolving_inward_is_refused(monkeypatch):
    import socket
    from neo.web.routes import push
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))])
    assert push.valid_endpoint("https://169.254.169.254.nip.io/x") is False


@pytest.mark.parametrize("path", ["/api/push/subscribe", "/push/subscribe"])
def test_subscribe_refuses_an_internal_endpoint(client, app, path):
    _login(client, app)
    r = client.post(path, json={"endpoint": "http://169.254.169.254/latest",
                                "keys": {"p256dh": "k", "auth": "a"}})
    assert r.status_code == 400
    assert app.state.store.list_push_subscriptions_for_user(ALEX) in ([], None)


# ------------------------------------- STIR/SHAKEN opt-in (no twilio)

def test_stir_gate_is_off_when_told_so_and_strict_when_on(monkeypatch):
    from neo.web.routes import pstn
    # Unset, the kind of install decides: test_safe_defaults.py.
    monkeypatch.setenv("VOICE_STIR_REQUIRED", "false")
    monkeypatch.delenv("VOICE_STIR_LEVELS", raising=False)
    assert pstn._stir_ok({}) is True
    monkeypatch.setenv("VOICE_STIR_REQUIRED", "true")
    assert pstn._stir_ok({}) is False
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Passed-B"}) is False
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Failed-A"}) is False
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Passed-A"}) is True
    monkeypatch.setenv("VOICE_STIR_LEVELS", "A,B")
    assert pstn._stir_ok({"StirVerstat": "TN-Validation-Passed-B"}) is True
