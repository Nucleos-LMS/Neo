"""Neo-held passkeys.

A provider can default an account to passkey-only, which locks Neo's
session browser out. Neo now holds its OWN passkey: a CDP virtual
authenticator answers navigator.credentials.create/get in the pane tab, the
key lands in the requester's vault (kind=passkey, encrypted), and it is
installed only on hosts its RP ID covers, only for a run allowed to use it.

What these pin:
  * vault: encrypted round-trip; the redacted and reveal-route views never
    carry the key; add_entry cannot forge a passkey; sign count only rises.
  * save bar: the offer on the wire has no key material; Save writes the
    REQUESTER's entry; Never / Undo work.
  * scoping (fake CDP): only the given entry, only on its RP ID's hosts,
    removed on navigating away; another requester's entry is never usable;
    a mutation test proves the scoping guard is what stops the leak.
  * real Chromium: register through credentials.create -> offer -> save ->
    sign in through credentials.get, and a foreign host sees nothing.
  * routes: reveal strips the key, passkey-auto is human-only, no sharing.
  * never-leaks: no key bytes in any socket message, act answer or log line.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pytest.importorskip("cryptography")

from neo.web import pane_credentials as pc  # noqa: E402
from neo.web import pane_passkeys as pp  # noqa: E402

OWNER = "owner@example.com"
ALEX = "alex@example.com"
RP = "passkey.test"


def _p256_pkcs8_b64() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    der = k.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption())
    return base64.b64encode(der).decode()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


@pytest.fixture
def vault(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    (d / "vault_master.key").write_bytes(Fernet.generate_key())
    (d / "vault_enabled.flag").write_text("")
    from neo.core import vault as v
    pp._CURRENT.clear()
    return v


def _add(v, owner=OWNER, rp=RP, key=None, cid=b"cred-1"):
    return v.add_passkey("Neo passkey - " + rp, rp_id=rp, credential_id=_b64(cid),
                         private_key=key or _p256_pkcs8_b64(), user_handle=_b64(b"uh"),
                         owner=owner)


# ------------------------------------------------------------------ vault


def test_encrypted_round_trip_and_redaction(vault):
    key = _p256_pkcs8_b64()
    e = _add(vault, key=key)
    assert e["kind"] == "passkey" and e["rp_id"] == RP and e["has_private_key"]
    assert "private_key" not in e and "credential_id" not in e and "user_handle" not in e
    # At rest: encrypted, not a byte of the key in the file.
    raw = (pathlib.Path(vault._store_file())).read_bytes()
    assert key.encode() not in raw and b"passkey.test" not in raw
    full = vault.reveal(e["id"])
    assert full["private_key"] == key
    # The reveal ROUTE's shape drops every server-only field.
    cv = vault.client_view(full)
    assert not set(cv) & vault.SERVER_ONLY_FIELDS
    assert key not in json.dumps(cv)
    # list views never carry it either
    assert key not in json.dumps(vault.list_entries(owner=OWNER))


def test_add_entry_cannot_forge_a_passkey(vault):
    with pytest.raises(Exception):
        vault.add_entry("x", "passkey", owner=OWNER)


def test_bad_rp_and_owner_refused(vault):
    for rp in ("https://passkey.test", "passkey.test/x", "a b.test", ""):
        with pytest.raises(vault.VaultError):
            _add(vault, rp=rp)
    with pytest.raises(vault.VaultError):
        _add(vault, owner="")


def test_sign_count_only_moves_forward_and_update_cannot_touch_key(vault):
    e = _add(vault)
    assert vault.set_passkey_sign_count(e["id"], 5)["sign_count"] == 5
    assert vault.set_passkey_sign_count(e["id"], 2)["sign_count"] == 5
    before = vault.reveal(e["id"])["private_key"]
    vault.update_entry(e["id"], private_key=_p256_pkcs8_b64(), rp_id="evil.test",
                       auto_use=True, label="renamed")
    after = vault.reveal(e["id"])
    assert after["private_key"] == before and after["rp_id"] == RP
    assert after["auto_use"] is False and after["label"] == "renamed"


# ----------------------------------------------------------- the save bar


def test_offer_carries_no_key_and_save_writes_requesters_entry(vault, caplog):
    caplog.set_level(logging.DEBUG)
    sent: list[dict] = []

    async def send(m):
        sent.append(m)
    key = _p256_pkcs8_b64()
    w = pc.CredentialWatcher(OWNER, send, vault_mod=vault)
    saved_hook: list = []
    w.on_passkey_saved = lambda eid, cid: saved_hook.append((eid, cid))

    async def go():
        o = await w.offer_passkey({"rpId": RP, "credentialId": _b64(b"c9"),
                                   "privateKey": key, "userHandle": _b64(b"u"),
                                   "signCount": 0, "userName": "owner"})
        assert o["action"] == "passkey" and o["host"] == RP
        assert o["label"] == "Neo passkey - " + RP
        # a duplicate credential is not offered twice
        assert await w.offer_passkey({"rpId": RP, "credentialId": _b64(b"c9"),
                                      "privateKey": key}) is None
        return await w.reply(o["id"], "save")
    res = asyncio.run(go())
    assert res["ok"] and res["action"] == "passkey" and res["undo"]
    rows = vault.list_entries(kind="passkey", owner=OWNER)
    assert [r["id"] for r in rows] == [res["entry_id"]]
    assert saved_hook == [(res["entry_id"], _b64(b"c9"))]
    blob = json.dumps(sent) + json.dumps(res) + caplog.text
    assert key not in blob and key[20:60] not in blob
    # Undo deletes it again
    asyncio.run(w.undo(res["id"]))
    assert vault.list_entries(kind="passkey", owner=OWNER) == []


def test_never_suppresses_future_passkey_offers(vault):
    async def send(m):
        pass
    w = pc.CredentialWatcher(OWNER, send, vault_mod=vault)

    async def go():
        o = await w.offer_passkey({"rpId": RP, "credentialId": _b64(b"a"),
                                   "privateKey": _p256_pkcs8_b64()})
        await w.reply(o["id"], "never")
        return await w.offer_passkey({"rpId": RP, "credentialId": _b64(b"b"),
                                      "privateKey": _p256_pkcs8_b64()})
    assert asyncio.run(go()) is None
    assert vault.list_entries(kind="passkey", owner=OWNER) == []


# ---------------------------------------------------------- scoping (fake CDP)


class FakeCDP:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.creds: dict[str, dict] = {}
        self.auth = None
        self.handlers: dict = {}

    def on(self, ev, fn):
        self.handlers[ev] = fn

    async def send(self, method, params=None):
        params = params or {}
        self.calls.append((method, params))
        if method == "WebAuthn.addVirtualAuthenticator":
            self.auth = "auth-1"
            return {"authenticatorId": "auth-1"}
        if method == "WebAuthn.removeVirtualAuthenticator":
            self.auth, self.creds = None, {}
        if method == "WebAuthn.addCredential":
            c = params["credential"]
            self.creds[c["credentialId"]] = dict(c)
        if method == "WebAuthn.removeCredential":
            self.creds.pop(params["credentialId"], None)
        if method == "WebAuthn.getCredentials":
            return {"credentials": [dict(c) for c in self.creds.values()]}
        return {}


class FakeFrame:
    def __init__(self, url):
        self.url = url


class FakePage:
    def __init__(self, url="about:blank"):
        self.url = url
        self.frames = [FakeFrame(url)]
        self.listeners: dict = {}

    def on(self, ev, fn):
        self.listeners[ev] = fn

    def remove_listener(self, ev, fn):
        self.listeners.pop(ev, None)

    def go(self, url):
        self.url = url
        self.frames = [FakeFrame(url)]


async def _mgr(vault, requester=OWNER, task=7):
    cdp, page = FakeCDP(), FakePage()
    m = await pp.attach(cdp, page, task_number=task, requester=requester, vault_mod=vault)
    return m, cdp, page


def _scenario_foreign_host_leak(vault) -> bool:
    """Allow a passkey for passkey.test, then sit on other.test: True when the
    credential ends up in the authenticator there (the leak)."""
    async def go():
        e = _add(vault)
        m, cdp, page = await _mgr(vault)
        m.allowed.add(e["id"])
        page.go("https://login.other.test/")
        await m.sync()
        return bool(cdp.creds)
    return asyncio.run(go())


def test_rp_in_scope_rules():
    assert pp.rp_in_scope("passkey.test", "passkey.test")
    assert pp.rp_in_scope("a.b.passkey.test", "passkey.test")
    assert pp.rp_in_scope("login.microsoft.com", "login.microsoft.com")
    assert not pp.rp_in_scope("evilpasskey.test", "passkey.test")
    assert not pp.rp_in_scope("passkey.test.evil.com", "passkey.test")
    assert not pp.rp_in_scope("microsoft.com", "login.microsoft.com")
    assert not pp.rp_in_scope("", "passkey.test")
    assert not pp.rp_in_scope("passkey.test", "")


def test_only_given_entry_only_on_its_hosts(vault):
    async def go():
        a = _add(vault, cid=b"A")
        b = _add(vault, cid=b"B")                     # NOT allowed, NOT auto
        m, cdp, page = await _mgr(vault)
        page.go("https://passkey.test/login")
        st = await m.sync()
        assert st["installed"] == [] and cdp.auth is None  # nothing until allowed
        code, out = await pp.use_entry(7, OWNER, a["id"])
        assert code == 200 and out["installed"] == [a["id"]]
        assert set(cdp.creds) == {_b64(b"A")}           # never B
        assert cdp.creds[_b64(b"A")]["rpId"] == RP
        page.go("https://other.test/")
        st = await m.sync()
        assert st["installed"] == [] and cdp.creds == {} and cdp.auth is None
        # back on the RP: re-installed (the permission is the session's)
        page.go("https://www.passkey.test/")
        await m.sync()
        assert set(cdp.creds) == {_b64(b"A")}
        # auto_use (the owner's switch) makes B usable without naming it
        vault.set_passkey_auto_use(b["id"], True)
        m.invalidate()
        await m.sync()
        assert set(cdp.creds) == {_b64(b"A"), _b64(b"B")}
        # stop clears the named permission; auto_use stays
        await m.stop()
        assert set(cdp.creds) == {_b64(b"B")}
    asyncio.run(go())


def test_frame_on_rp_host_counts(vault):
    async def go():
        e = _add(vault, rp="login.microsoft.com")
        m, cdp, page = await _mgr(vault)
        m.allowed.add(e["id"])
        page.go("https://portal.example.com/")
        page.frames.append(FakeFrame("https://login.microsoft.com/common/oauth2"))
        await m.sync()
        assert len(cdp.creds) == 1
    asyncio.run(go())


def test_cross_requester_isolation(vault):
    async def go():
        theirs = _add(vault, owner=ALEX, cid=b"alex")
        m, cdp, page = await _mgr(vault, requester=OWNER)
        page.go("https://passkey.test/")
        # naming another requester's entry: refused before anything installs
        code, out = await pp.route_act(7, OWNER, {"action": "passkey_use",
                                                 "entry_id": theirs["id"]})
        assert code == 404 and out["error"] == "no_entry"
        # even forced into the allowed set, it is not the requester's: never usable
        m.allowed.add(theirs["id"])
        m.invalidate()
        await m.sync()
        assert cdp.creds == {}
        # auto_use on ALEX's entry does not reach OWNER's pane
        vault.set_passkey_auto_use(theirs["id"], True)
        m.invalidate()
        await m.sync()
        assert cdp.creds == {}
        # a guest is refused outright
        code, out = await pp.route_act(7, OWNER, {"action": "passkey_status"}, is_guest=True)
        assert code == 403
        # and a login entry is not a passkey
        login = vault.add_entry("L", "login", url="https://passkey.test", username="n",
                                password="pw", owner=OWNER)
        code, out = await pp.route_act(7, OWNER, {"action": "passkey_use",
                                                 "entry_id": login["id"]})
        assert code == 404 and out["error"] == "not_a_passkey"
    asyncio.run(go())


def test_mutation_scoping_guard_is_what_stops_the_leak(vault, monkeypatch):
    """Break rp_in_scope and the foreign-host scenario must leak; restore it
    and it must not. A test that passes either way guards nothing."""
    assert _scenario_foreign_host_leak(vault) is False
    monkeypatch.setattr(pp, "rp_in_scope", lambda host, rp: True)
    pp._CURRENT.clear()
    assert _scenario_foreign_host_leak(vault) is True


def test_sign_count_persisted_from_assertion_event(vault):
    async def go():
        e = _add(vault)
        m, cdp, page = await _mgr(vault)
        page.go("https://passkey.test/")
        await pp.use_entry(7, OWNER, e["id"])
        cdp.handlers["WebAuthn.credentialAsserted"](
            {"authenticatorId": "auth-1",
             "credential": {"credentialId": _b64(b"cred-1"), "signCount": 3}})
        assert vault.get_entry_safe(e["id"])["sign_count"] == 3
    asyncio.run(go())


def test_no_pane_and_reattach_carries_permission(vault):
    async def go():
        e = _add(vault)
        code, out = await pp.route_act(9, OWNER, {"action": "passkey_status"})
        assert code == 409 and out["error"] == "no_pane"
        cdp, page = FakeCDP(), FakePage("https://passkey.test/")
        m1 = await pp.attach(cdp, page, task_number=9, requester=OWNER, vault_mod=vault)
        await pp.use_entry(9, OWNER, e["id"])
        cdp2 = FakeCDP()
        m2 = await pp.attach(cdp2, page, task_number=9, requester=OWNER, vault_mod=vault)
        assert pp.current(9, OWNER) is m2 and e["id"] in m2.allowed
        assert set(cdp2.creds) == {_b64(b"cred-1")} and cdp.creds == {}
        assert m1._closed
    asyncio.run(go())


# ------------------------------------------------------------- real Chromium


HTML = """<html><body><h1>Passkey test</h1></body></html>"""

CREATE_JS = """async () => {
  const c = await navigator.credentials.create({publicKey: {
    challenge: new Uint8Array(32), rp: {id: 'passkey.test', name: 'Passkey Test'},
    user: {id: new TextEncoder().encode('user-1'), name: 'owner', displayName: 'Avery'},
    pubKeyCredParams: [{type: 'public-key', alg: -7}],
    authenticatorSelection: {residentKey: 'required', userVerification: 'required'},
    timeout: 5000}});
  return c ? c.id : null;
}"""

GET_JS = """async () => {
  try {
    const a = await navigator.credentials.get({publicKey: {
      challenge: new Uint8Array(32), rpId: 'passkey.test',
      userVerification: 'required', timeout: 2000}});
    return a ? 'ok:' + a.id : 'none';
  } catch (e) { return 'err:' + e.name; }
}"""


def test_register_save_and_sign_in_in_real_chromium(vault, caplog):
    pw_mod = pytest.importorskip("playwright.async_api")
    caplog.set_level(logging.DEBUG)

    async def go():
        sent: list[dict] = []

        async def send(m):
            sent.append(m)
        w = pc.CredentialWatcher(OWNER, send, vault_mod=vault)
        async with pw_mod.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no chromium: {e}")
            ctx = await b.new_context()

            async def route(r):
                await r.fulfill(status=200, content_type="text/html", body=HTML)
            await ctx.route("https://passkey.test/**", route)
            await ctx.route("https://other.test/**", route)
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("WebAuthn.enable", {"enableUI": False})
            m = await pp.attach(cdp, page, task_number=11, requester=OWNER,
                                cred_watch=w, vault_mod=vault)
            await page.goto("https://passkey.test/")
            # No authenticator yet: a sign-in finds nothing.
            assert (await page.evaluate(GET_JS)).startswith("err:")

            # REGISTER: armed explicitly, the page creates, the bar offers.
            code, out = await pp.route_act(11, OWNER, {"action": "passkey_register"})
            assert code == 200 and out["registering"]
            cid = await page.evaluate(CREATE_JS)
            assert cid
            await m.check_new()   # the poll; the credentialAdded event may win
            for _ in range(30):
                if any(x.get("t") == "cred_offer" for x in sent):
                    break
                await asyncio.sleep(0.1)
            offers = [x for x in sent if x.get("t") == "cred_offer"]
            assert len(offers) == 1 and offers[0]["host"] == RP  # offered ONCE
            res = await w.reply(offers[0]["id"], "save")
            assert res["ok"]
            eid = res["entry_id"]
            full = vault.reveal(eid)
            key = full["private_key"]
            assert full["rp_id"] == RP and full["owner"] == OWNER

            # Disarm and forget the session's permission: nothing installed.
            await m.stop()
            await page.goto("https://passkey.test/again")
            await m.sync()
            assert (await page.evaluate(GET_JS)).startswith("err:")

            # USE: name the entry; sign in works with no prompt.
            code, out = await pp.route_act(11, OWNER, {"action": "passkey_use",
                                                      "entry_id": eid})
            assert code == 200 and out["in_scope"]
            r = await page.evaluate(GET_JS)
            assert r.startswith("ok:"), r
            for _ in range(20):
                if vault.get_entry_safe(eid)["sign_count"] > 0:
                    break
                await asyncio.sleep(0.1)
            assert vault.get_entry_safe(eid)["sign_count"] > 0

            # Foreign host: navigating there removes it (by the request hook).
            await page.goto("https://other.test/")
            for _ in range(20):
                if not m.installed:
                    break
                await asyncio.sleep(0.1)
            await m.sync()
            assert m.installed == {} and m.auth_id is None
            assert await page.evaluate(
                "PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()") is False

            # Back on the RP: the request hook re-installs before the page asks.
            await page.goto("https://passkey.test/back")
            for _ in range(30):
                if m.installed:
                    break
                await asyncio.sleep(0.1)
            assert (await page.evaluate(GET_JS)).startswith("ok:")
            await b.close()
        blob = json.dumps(sent) + json.dumps(out) + caplog.text
        assert key not in blob and key[30:70] not in blob
    asyncio.run(go())


# ------------------------------------------------------------------ routes


@pytest.fixture
def app(monkeypatch, tmp_path):
    pytest.importorskip("authlib")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "passkey.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{ALEX}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    monkeypatch.delenv("NEO_TURN_API_AUTH", raising=False)
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    for who in (OWNER, ALEX):
        base.add_invited_user(who, role="member")
    base.set_user_role(OWNER, "super_admin")
    tn, _ = base.get_or_create_task(thread_ts="web-pk", session_uuid="u1",
                                    conversation_id=None, local_task_id="web-pk",
                                    user_message="pk", now=1000, task_kind="dm_claude",
                                    owner_email=OWNER)
    from neo.core import vault
    key = _p256_pkcs8_b64()
    e = vault.add_passkey("Neo passkey - " + RP, rp_id=RP, credential_id=_b64(b"r"),
                          private_key=key, user_handle=_b64(b"h"), owner=OWNER)
    a.state._t = {"task": tn, "eid": e["id"], "key": key}
    return a


class _FakeOAuthClient:
    async def authorize_access_token(self, request):
        return {"userinfo": {"email": OWNER, "name": "Avery"}}


class _FakeOAuth:
    def create_client(self, name):
        return _FakeOAuthClient()


def _human(app):
    from fastapi.testclient import TestClient
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth()
    assert c.get("/auth/google/callback?code=x", follow_redirects=False).status_code == 302
    return c


def test_routes_reveal_strips_key_and_no_share(app):
    c = _human(app)
    eid, key = app.state._t["eid"], app.state._t["key"]
    r = c.post(f"/api/vault/{eid}/reveal", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert key not in r.text and "private_key" not in r.text
    lst = c.get("/api/vault", headers={"accept": "application/json"})
    assert lst.status_code == 200 and key not in lst.text
    s = c.post(f"/api/vault/{eid}/share", json={"email": ALEX},
               headers={"accept": "application/json"})
    assert s.status_code == 400 and "passkeys_not_shareable" in s.text


def test_passkey_auto_is_human_only(app):
    from fastapi.testclient import TestClient
    from neo.core import turn_principal as tp
    eid = app.state._t["eid"]
    loop = TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 51000))
    h = {"accept": "application/json", tp.HEADER: tp.mint(app.state._t["task"], OWNER)}
    r = loop.post(f"/api/vault/{eid}/passkey-auto", json={"on": True}, headers=h)
    assert r.status_code == 403, r.text
    from neo.core import vault
    assert vault.get_entry_safe(eid)["auto_use"] is False
    c = _human(app)
    r = c.post(f"/api/vault/{eid}/passkey-auto", json={"on": True},
               headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert vault.get_entry_safe(eid)["auto_use"] is True
