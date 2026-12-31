"""Save-to-vault prompts + authenticator capture.

Unit: CredentialWatcher decisions against a fake vault (no secret ever in an
offer; save / update / none; never; auto key save + undo; manual add).
Real Chromium: CAPTURE_JS on a login form, a sign-up form (new password) and
an authenticator setup page reaches the watcher through the binding.
"""
from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web import pane_credentials as pc  # noqa: E402

KEY = "JBSWY3DPEHPK3PXP" * 2  # 32 base32 chars


class FakeVault:
    def __init__(self):
        self.entries: dict[str, dict] = {}
        self.n = 0

    def is_provisioned(self):
        return True

    def _red(self, e):
        r = {k: v for k, v in e.items() if k not in ("password", "totp_secret")}
        r["has_password"] = bool(e.get("password"))
        r["has_totp"] = bool(e.get("totp_secret"))
        return r

    def list_entries(self, kind=None, owner=None, owner_is_primary=False):
        return [self._red(e) for e in self.entries.values()
                if (kind is None or e["kind"] == kind) and e.get("owner") == owner]

    def get_entry_safe(self, i):
        e = self.entries.get(str(i))
        return self._red(e) if e else None

    def reveal(self, i):
        return dict(self.entries[str(i)])

    def add_entry(self, label, kind, *, url="", username="", password="",
                  totp_secret="", owner="", **_):
        self.n += 1
        e = {"id": str(self.n), "label": label, "kind": kind, "url": url, "urls": [],
             "username": username, "password": password, "totp_secret": totp_secret,
             "owner": owner}
        self.entries[e["id"]] = e
        return self._red(e)

    def update_entry(self, i, **f):
        self.entries[str(i)].update(f)
        return self._red(self.entries[str(i)])

    def add_site(self, i, url):
        return self._red(self.entries[str(i)]), False

    def delete_entry(self, i):
        return self.entries.pop(str(i), None) is not None


def _w(vault, **kw):
    sent: list[dict] = []

    async def send(m):
        sent.append(m)

    w = pc.CredentialWatcher("owner@example.com", send, vault_mod=vault, **kw)
    return w, sent


def run(c):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(c)


def _no_secret(msgs, *secrets):
    blob = json.dumps(msgs)
    for s in secrets:
        assert s not in blob, "a secret reached the client"


def test_new_login_offers_save_and_save_writes_owned_entry():
    v = FakeVault()
    w, sent = _w(v)

    async def go():
        o = await w.handle("https://app.acme.io/login", {"kind": "login", "username": "owner", "password": "pw-123"})
        assert o["action"] == "save" and o["host"] == "app.acme.io" and o["username"] == "owner"
        r = await w.reply(o["id"], "save")
        assert r["ok"] and r["choice"] == "save"
    run(go())
    (e,) = v.entries.values()
    assert e["owner"] == "owner@example.com" and e["password"] == "pw-123" and e["username"] == "owner"
    assert e["url"] == "https://app.acme.io"
    _no_secret(sent, "pw-123")


def test_same_password_already_saved_notices_changed_password_offers_update():
    v = FakeVault()
    v.add_entry("Acme", "login", url="https://acme.io", username="member", password="old", owner="owner@example.com")
    w, sent = _w(v)

    async def go():
        n = await w.handle("https://login.acme.io/", {"kind": "login", "username": "member", "password": "old"})
        assert n["action"] == "saved" and n["id"] == ""  # a notice, nothing to confirm
        o = await w.handle("https://login.acme.io/", {"kind": "login", "username": "Member", "password": "new1", "new_password": True})
        assert o["action"] == "update" and o["label"] == "Acme" and o["new_password"]
        await w.reply(o["id"], "save")
    run(go())
    assert v.entries["1"]["password"] == "new1" and len(v.entries) == 1
    _no_secret(sent, "new1", "old")


def test_details_peek_returns_pending_plaintext_without_consuming_the_offer():
    """The Details view's eye: the offer's own password, on request only."""
    v = FakeVault()
    w, sent = _w(v)

    async def go():
        o = await w.handle("https://acme.io/login", {"kind": "login", "username": "owner", "password": "pw-peek"})
        _no_secret(sent, "pw-peek")              # the offer itself never carries it
        assert o["entry_id"] is None
        pk = w.peek(o["id"])
        assert pk == {"t": "cred_peek", "id": o["id"], "ok": True, "password": "pw-peek"}
        assert (await w.reply(o["id"], "save"))["ok"]   # still pending after a peek
        assert w.peek(o["id"])["ok"] is False           # gone once answered
        assert w.peek("nope")["error"] == "expired"
    run(go())


def test_details_new_entry_saves_the_humans_edits():
    v = FakeVault()
    w, _ = _w(v)

    async def go():
        o = await w.handle("https://app.acme.io/login", {"kind": "login", "username": "owner", "password": "typed"})
        r = await w.reply(o["id"], "save", edits={
            "label": "Acme work", "username": "mailbox902@mail.example", "password": "edited-pw",
            "url": "https://app.acme.io/home", "note": "billing admin"})
        assert r["ok"] and r["label"] == "Acme work"
    run(go())
    (e,) = v.entries.values()
    assert e["label"] == "Acme work" and e["username"] == "mailbox902@mail.example"
    assert e["password"] == "edited-pw" and e["note"] == "billing admin"
    assert e["url"] == "https://app.acme.io/home" and e["owner"] == "owner@example.com"


def test_details_update_existing_carries_entry_id_and_edits():
    v = FakeVault()
    v.add_entry("Acme", "login", url="https://acme.io", username="owner", password="pw-OLD-1", owner="owner@example.com")
    w, sent = _w(v)

    async def go():
        o = await w.handle("https://acme.io/", {"kind": "login", "username": "owner", "password": "pw-NEW-9"})
        assert o["action"] == "update" and o["entry_id"] == "1"
        await w.reply(o["id"], "save", edits={"label": "Acme (main)", "username": "owner2", "password": ""})
    run(go())
    e = v.entries["1"]
    # "" password = keep the captured one; label/username edits applied.
    assert e["password"] == "pw-NEW-9" and e["label"] == "Acme (main)" and e["username"] == "owner2"
    assert len(v.entries) == 1
    _no_secret(sent, "pw-NEW-9")


def test_another_users_entry_is_not_matched():
    v = FakeVault()
    v.add_entry("Acme", "login", url="https://acme.io", username="owner", password="pw", owner="mailbox1028@mail.example")
    w, _ = _w(v)
    o = run(w.handle("https://acme.io/", {"kind": "login", "username": "owner", "password": "pw"}))
    assert o["action"] == "save"


def test_multi_step_login_carries_the_username_page_over():
    v = FakeVault()
    w, _ = _w(v)

    async def go():
        assert await w.handle("https://accounts.acme.io/u", {"kind": "username", "username": "mailbox902@mail.example"}) is None
        o = await w.handle("https://accounts.acme.io/p", {"kind": "login", "username": "", "password": "pw"})
        assert o["username"] == "mailbox902@mail.example"
    run(go())


def test_never_silences_the_site_and_dismiss_writes_nothing():
    v = FakeVault()
    w, _ = _w(v)

    async def go():
        o = await w.handle("https://a.acme.io/", {"kind": "login", "username": "u", "password": "p"})
        assert (await w.reply(o["id"], "dismiss"))["choice"] == "dismiss"
        o = await w.handle("https://a.acme.io/", {"kind": "login", "username": "u", "password": "p"})
        await w.reply(o["id"], "never")
        assert await w.handle("https://b.acme.io/", {"kind": "login", "username": "u", "password": "p2"}) is None
    run(go())
    assert v.entries == {}


def test_non_http_and_expired_offers():
    v = FakeVault()
    w, _ = _w(v)
    assert run(w.handle("chrome://settings", {"kind": "login", "username": "u", "password": "p"})) is None
    assert run(w.reply("nope", "save"))["error"] == "expired"


def test_disabled_without_requester():
    w = pc.CredentialWatcher(None, lambda m: None, vault_mod=FakeVault())
    assert w.enabled is False
    assert run(w.handle("https://a.io", {"kind": "login", "password": "p"})) is None


def test_parse_totp_uri_and_key():
    p = pc.parse_totp({"uri": f"otpauth://totp/Acme:mailbox902%40mail.example?secret={KEY}&issuer=Acme"})
    assert p == {"secret": KEY, "issuer": "Acme", "account": "mailbox902@mail.example"}
    assert pc.parse_totp({"secret": "jbsw y3dp ehpk 3pxp"})["secret"] == "JBSWY3DPEHPK3PXP"
    assert pc.parse_totp({"uri": f"otpauth://totp/x?secret={KEY}&digits=8"}) is None
    assert pc.parse_totp({"uri": f"otpauth://hotp/x?secret={KEY}"}) is None
    assert pc.parse_totp({"secret": "not a key"}) is None


def test_authenticator_setup_is_auto_saved_filled_and_undoable():
    v = FakeVault()
    v.add_entry("Acme", "login", url="https://acme.io", username="owner", password="pw", owner="owner@example.com")
    filled = []

    async def fill(eid):
        filled.append(eid)
        return True
    w, sent = _w(v, fill_code=fill)

    async def go():
        r = await w.handle("https://acme.io/security/2fa", {"kind": "totp", "uri": f"otpauth://totp/Acme:owner?secret={KEY}"})
        assert r["t"] == "cred_saved" and r["auto"] and r["entry_id"] == "1" and r["filled_code"] and r["undo"]
        # the same key seen again on the next DOM change is not re-saved
        assert await w.handle("https://acme.io/security/2fa", {"kind": "totp", "secret": KEY}) is None
        assert v.entries["1"]["totp_secret"] == KEY
        assert (await w.undo(r["id"]))["ok"]
    run(go())
    assert v.entries["1"]["totp_secret"] == "" and filled == ["1"]
    _no_secret(sent, KEY)


def test_new_account_key_then_password_lands_in_one_entry():
    v = FakeVault()
    w, _ = _w(v)

    async def go():
        o = await w.handle("https://new.io/signup", {"kind": "login", "username": "neo", "password": "s3cret", "new_password": True})
        assert o["action"] == "save"
        r = await w.handle("https://new.io/mfa", {"kind": "totp", "secret": KEY})
        assert r["ok"] and r["auto"]
        await w.reply(o["id"], "save")
    run(go())
    (e,) = v.entries.values()
    assert e["username"] == "neo" and e["password"] == "s3cret" and e["totp_secret"] == KEY


def test_offer_mode_folds_key_into_pending_login():
    v = FakeVault()
    w, _ = _w(v, auto_totp=False)

    async def go():
        o = await w.handle("https://new.io/signup", {"kind": "login", "username": "neo", "password": "s"})
        t = await w.handle("https://new.io/mfa", {"kind": "totp", "secret": KEY})
        assert t["t"] == "cred_offer" and t["action"] == "totp"
        assert (await w.reply(t["id"], "save"))["deferred"]
        r = await w.reply(o["id"], "save")
        assert r["with_totp"]
    run(go())
    (e,) = v.entries.values()
    assert e["totp_secret"] == KEY and e["password"] == "s"


def test_manual_add_authenticator():
    v = FakeVault()
    w, _ = _w(v)

    async def go():
        assert (await w.add_totp("https://x.io/a", "nope"))["error"] == "bad_key"
        assert (await w.add_totp("", KEY))["error"] == "no_site"
        r = await w.add_totp("https://x.io/a", KEY.lower())
        assert r["ok"] and r["entry_id"]
    run(go())
    (e,) = v.entries.values()
    assert e["totp_secret"] == KEY and e["url"] == "https://x.io"


def test_a_reattached_page_reports_to_the_new_session():
    class P:  # weakref-able stand-in for a Playwright page
        frames: list = []

        def __init__(self):
            self.bound = []

        async def expose_binding(self, name, fn):
            self.bound.append(fn)

        async def add_init_script(self, js):
            pass
    v = FakeVault()
    a, sent_a = _w(v)
    b, sent_b = _w(v)
    p = P()

    async def go():
        await a.attach(p)
        await b.attach(p)
        assert len(p.bound) == 1  # exposed once
        class F:
            url = "https://acme.io/login"
        await p.bound[0]({"frame": F()}, {"kind": "login", "username": "u", "password": "p"})
    run(go())
    assert sent_a == [] and sent_b and sent_b[0]["t"] == "cred_offer"


def test_a_login_in_an_about_srcdoc_frame_is_offered_for_the_page_it_sits_in():
    # The framed shape: the login form lives in a frame whose URL
    # is about:srcdoc / about:blank. Such a frame inherits its parent's
    # origin, so the offer is for the nearest http(s) ancestor, not dropped.
    class P:
        frames: list = []
        url = "https://acme.io/start"

        def __init__(self):
            self.bound = []

        async def expose_binding(self, name, fn):
            self.bound.append(fn)

        async def add_init_script(self, js):
            pass

    class Top:
        url = "https://login.acme.io/signin"
        parent_frame = None

    class Inner:
        url = "about:srcdoc"
        parent_frame = Top()

    class Orphan:
        url = "about:blank"
        parent_frame = None

    v = FakeVault()
    w, sent = _w(v)
    p = P()

    async def go():
        await w.attach(p)
        await p.bound[0]({"frame": Inner()}, {"kind": "login", "username": "u", "password": "p"})
        await p.bound[0]({"frame": Orphan()}, {"kind": "login", "username": "v", "password": "q"})
    run(go())
    offers = [m for m in sent if m["t"] == "cred_offer"]
    assert [o["host"] for o in offers] == ["login.acme.io", "acme.io"]


# ---------------------------------------------------------------- Chromium
PAGES = {
    "/login": """<form onsubmit="event.preventDefault()"><input name=email value="">
      <input type=password name=pw><button type=submit>Sign in</button></form>""",
    "/signup": """<div><input id=user autocomplete=username><input type=password id=a autocomplete=new-password>
      <input type=password id=b><button id=go>Create account</button></div>""",
    "/mfa": f"""<h1>Set up two-factor authentication</h1><p>Can't scan? Enter this setup key:</p>
      <code>{' '.join(KEY[i:i+4] for i in range(0, len(KEY), 4))}</code><input id=code inputmode=numeric>""",
}


def test_capture_js_in_real_chromium():
    pw_mod = pytest.importorskip("playwright.async_api")

    async def go():
        v = FakeVault()
        sent: list[dict] = []

        async def send(m):
            sent.append(m)
        w = pc.CredentialWatcher("owner@example.com", send, vault_mod=v)
        async with pw_mod.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no chromium: {e}")
            ctx = await b.new_context()

            async def route(r):
                path = "/" + r.request.url.split("/", 3)[3].split("?")[0]
                await r.fulfill(status=200, content_type="text/html",
                                body="<html><body>" + PAGES.get(path, "") + "</body></html>")
            await ctx.route("https://site.test/**", route)
            page = await ctx.new_page()
            await w.attach(page)

            await page.goto("https://site.test/login")
            await page.fill("input[name=email]", "owner@site.test")
            await page.fill("input[type=password]", "hunter22")
            await page.press("input[type=password]", "Enter")
            for _ in range(40):
                if sent:
                    break
                await asyncio.sleep(0.05)
            assert sent and sent[-1]["t"] == "cred_offer" and sent[-1]["action"] == "save"
            assert sent[-1]["username"] == "owner@site.test" and sent[-1]["host"] == "site.test"
            await w.reply(sent[-1]["id"], "save")

            await page.goto("https://site.test/signup")
            await page.fill("#user", "neo-new")
            await page.fill("#a", "Brand-New-1")
            await page.fill("#b", "Brand-New-1")
            n = len(sent)
            await page.click("#go")
            for _ in range(40):
                if len(sent) > n:
                    break
                await asyncio.sleep(0.05)
            o = sent[-1]
            assert o["t"] == "cred_offer" and o["new_password"] and o["username"] == "neo-new"

            n = len(sent)
            await page.goto("https://site.test/mfa")
            for _ in range(80):
                if any(m["t"] == "cred_saved" for m in sent[n:]):
                    break
                await asyncio.sleep(0.05)
            r = next(m for m in sent[n:] if m["t"] == "cred_saved")
            assert r["t"] == "cred_saved" and r["action"] == "totp" and r["auto"]
            await b.close()
        _no_secret(sent, "hunter22", "Brand-New-1", KEY)
        keys = [e for e in v.entries.values() if e["totp_secret"] == KEY]
        assert keys
    run(go())
