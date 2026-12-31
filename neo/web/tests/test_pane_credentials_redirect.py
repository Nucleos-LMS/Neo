"""A save prompt survives a cross-site sign-in round trip (BUG-M1).

Signing in to an app with Microsoft in the right-pane browser goes app -> login.microsoftonline.com -> back to the app. Neo's save
bar must not then answer "That prompt expired. Submit the form again" and leave
the new password unsaved.

This drives the REAL route (bs._run_session over a real Chromium) through the
same shape on two local origins: the app redirects to a fake IdP, the IdP
takes the username (Next), then the password (Sign in, a real form POST),
asks "Stay signed in?" (Yes), and redirects back to the app. The Save tap
made on the prompt the human was shown must land in the vault after the
round trip.
"""
from __future__ import annotations

import asyncio
import html
import http.server
import json
import pathlib
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web import pane_credentials as pc  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_pane_credentials import FakeVault  # noqa: E402
from neo.web.tests.test_pane_credentials_reconnect import _WS, _until  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
TASK = 12


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    pc._STATES.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()
    bs._PANES.clear()
    bs._PANE_DRIVERS.clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    monkeypatch.delenv("NEO_VAULT_SAVE_PROMPT", raising=False)
    yield
    pc._STATES.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()


def _serve(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _page(body: str) -> bytes:
    return ("<!doctype html><html><body>" + body + "</body></html>").encode()


@pytest.fixture
def sites():
    """(app login url, idp origin, app origin). The app lives on 127.0.0.1,
    the IdP on localhost: two hosts, two registrable domains."""
    ports: dict[str, int] = {}

    class App(http.server.BaseHTTPRequestHandler):
        def _send(self, code, body=b"", loc=None):
            self.send_response(code)
            if loc:
                self.send_header("Location", loc)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path == "/login":
                ret = f"http://127.0.0.1:{ports['app']}/callback"
                return self._send(302, loc=f"http://localhost:{ports['idp']}/authorize?redirect_uri={ret}")
            if path == "/callback":
                return self._send(302, loc="/home")
            if path == "/popup":
                ret = f"http://127.0.0.1:{ports['app']}/popup-done"
                url = f"http://localhost:{ports['idp']}/authorize?redirect_uri={ret}"
                return self._send(200, _page(
                    "<h1>Acme App</h1><button id=ms onclick=\"window.open('" + url
                    + "', 'msal', 'width=500,height=600')\">Sign in with Microsoft</button>"
                    "<script>window.addEventListener('message', function () {"
                    " location.href = '/home'; });</script>"))
            if path == "/popup-done":
                return self._send(200, _page(
                    "<h1>Done</h1><script>try { window.opener.postMessage('ok', '*'); }"
                    " catch (e) {} setTimeout(function () { window.close(); }, 300);</script>"))
            return self._send(200, _page("<h1>Welcome to the app</h1>"))

        def log_message(self, *a):
            pass

    class Idp(http.server.BaseHTTPRequestHandler):
        def _send(self, code, body=b"", loc=None):
            self.send_response(code)
            if loc:
                self.send_header("Location", loc)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def _form(self):
            n = int(self.headers.get("Content-Length") or 0)
            return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}

        def do_GET(self):  # noqa: N802
            q = parse_qs(urlparse(self.path).query)
            ret = html.escape((q.get("redirect_uri") or [""])[0])
            return self._send(200, _page(
                "<h1>Sign in</h1><form method=post action=/password>"
                f"<input type=hidden name=ret value='{ret}'>"
                "<input id=user type=email name=loginfmt autocomplete=username>"
                "<input id=next type=submit value=Next></form>"))

        def do_POST(self):  # noqa: N802
            f = self._form()
            ret = html.escape(f.get("ret", ""))
            path = urlparse(self.path).path
            if path == "/password":
                return self._send(200, _page(
                    f"<h1>Enter password</h1><div>{html.escape(f.get('loginfmt', ''))}</div>"
                    "<form method=post action=/kmsi>"
                    f"<input type=hidden name=ret value='{ret}'>"
                    "<input id=pw type=password name=passwd autocomplete=current-password>"
                    "<input id=signin type=submit value='Sign in'></form>"))
            if path == "/kmsi":
                return self._send(200, _page(
                    "<h1>Stay signed in?</h1><form method=post action=/done>"
                    f"<input type=hidden name=ret value='{ret}'>"
                    "<input type=checkbox name=DontShowAgain>"
                    "<input id=yes type=submit value=Yes></form>"))
            return self._send(302, loc=f.get("ret") or "/")

        def log_message(self, *a):
            pass

    app, idp = _serve(App), _serve(Idp)
    ports["app"], ports["idp"] = app.server_address[1], idp.server_address[1]
    yield (f"http://127.0.0.1:{ports['app']}/login",
           f"http://localhost:{ports['idp']}", f"http://127.0.0.1:{ports['app']}")
    app.shutdown()
    idp.shutdown()


async def _start(ws, url):
    s = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, TASK,
                                            requester=REQ, start_url=url))
    try:
        await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
    except asyncio.TimeoutError:
        s.cancel()
        pytest.skip("chromium unavailable")
    return s


async def _end(ws, s):
    if s.done():
        return
    ws.q.put_nowait({"t": "control", "who": "you"})
    await _until(lambda: (bs._PANES.get(TASK) or {}).get("control") == "you", 10)
    ws.q.put_nowait({"t": "close"})
    ws.q.put_nowait(None)
    try:
        await asyncio.wait_for(s, 30)
    except BaseException:  # noqa: BLE001
        s.cancel()


def _shown(ws):
    """The prompt the client is showing NOW: the last cred_offer, unless a
    later cred_none / cred_saved for it cleared the bar (BrowserPane.tsx)."""
    shown = None
    for m in ws.sent:
        if m.get("t") == "cred_offer":
            shown = m
        elif m.get("t") == "cred_none":
            shown = None
        elif m.get("t") == "cred_saved" and shown and m.get("id") == shown.get("id"):
            shown = None
    return shown


async def _url_is(act, prefix, secs=20.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        try:
            u = bs._PANE_DRIVERS[TASK]["url"]() or ""
        except Exception:  # noqa: BLE001
            u = ""
        if u.startswith(prefix):
            return True
        await asyncio.sleep(0.1)
    return False


def test_save_after_a_cross_site_sign_in_round_trip_lands(monkeypatch, sites):
    pytest.importorskip("playwright.async_api")
    login, idp, app = sites
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    v = FakeVault()
    monkeypatch.setattr(pc.CredentialWatcher, "_v", lambda self: v)

    async def go():
        ws = _WS()
        s = await _start(ws, login)
        try:
            ws.q.put_nowait({"t": "control", "who": "neo"})
            await asyncio.sleep(0.2)
            act = bs._PANE_DRIVERS[TASK]["act"]
            assert await _url_is(act, idp), "the app sent us to the IdP"
            for step in ({"action": "type", "selector": "#user", "text": "owner@acme.example"},
                         {"action": "click", "selector": "#next"}):
                code, out = await act(step)
                assert code == 200, out
            code, out = await act({"action": "wait", "selector": "#pw"})
            assert code == 200, out
            code, out = await act({"action": "type", "selector": "#pw", "text": "Sample-New-Value-9"})
            assert code == 200, out
            code, out = await act({"action": "click", "selector": "#signin"})
            assert code == 200, out
            code, out = await act({"action": "wait", "selector": "#yes"})
            assert code == 200, out
            code, out = await act({"action": "click", "selector": "#yes"})
            assert code == 200, out
            assert await _url_is(act, app + "/home"), "the IdP sent us back to the app"
            await asyncio.sleep(1.5)  # let any late capture / nav handling settle

            offers = [m for m in ws.sent if m.get("t") == "cred_offer"]
            assert offers, [m for m in ws.sent if str(m.get("t", "")).startswith("cred")]
            # ONE prompt for one sign-in: the click, the form's submit and its
            # pagehide all carry the same login, and every copy of the
            # prompt names the same id (a fresh id per copy is what left a
            # Save bar holding an id the server had already dropped).
            assert {m["id"] for m in offers} == {offers[0]["id"]}, offers
            shown = _shown(ws)
            assert shown and shown["id"] == offers[0]["id"], shown
            assert shown["action"] == "save" and shown["username"] == "owner@acme.example", shown
            # The tap the human made on the FIRST prompt they saw (e.g. queued
            # by BrowserPane while its socket reconnected) still lands.
            ws.q.put_nowait({"t": "cred_reply", "id": offers[0]["id"], "choice": "save"})
            saved = await _until(lambda: next((m for m in ws.sent if m.get("t") == "cred_saved"), None))
            assert saved and saved["ok"], (saved, [m for m in ws.sent if str(m.get("t", "")).startswith("cred")])
            assert "Sample-New-Value-9" not in json.dumps(ws.sent)
        finally:
            await _end(ws, s)

    asyncio.run(asyncio.wait_for(go(), 150))
    (e,) = v.entries.values()
    assert (e["owner"], e["username"], e["password"]) == (REQ, "owner@acme.example", "Sample-New-Value-9")


def test_save_after_a_popup_sign_in_closes_lands(monkeypatch, sites):
    """MSAL loginPopup: the sign-in runs in a window.open popup that closes
    itself; the stream hands back to the app tab, which reloads."""
    pytest.importorskip("playwright.async_api")
    login, idp, app = sites
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    v = FakeVault()
    monkeypatch.setattr(pc.CredentialWatcher, "_v", lambda self: v)

    async def go():
        ws = _WS()
        s = await _start(ws, app + "/popup")
        try:
            ws.q.put_nowait({"t": "control", "who": "neo"})
            await asyncio.sleep(0.2)
            act = bs._PANE_DRIVERS[TASK]["act"]
            code, out = await act({"action": "click", "selector": "#ms"})
            assert code == 200, out
            assert await _url_is(act, idp), "the popup is streamed"
            for step in ({"action": "wait", "selector": "#user"},
                         {"action": "type", "selector": "#user", "text": "owner@acme.example"},
                         {"action": "click", "selector": "#next"},
                         {"action": "wait", "selector": "#pw"},
                         {"action": "type", "selector": "#pw", "text": "Sample-New-Value-9"},
                         {"action": "click", "selector": "#signin"},
                         {"action": "wait", "selector": "#yes"},
                         {"action": "click", "selector": "#yes"}):
                code, out = await act(step)
                assert code == 200, (step, out)
            assert await _url_is(act, app + "/home"), "back on the app tab"
            await asyncio.sleep(2.0)
            offers = [m for m in ws.sent if m.get("t") == "cred_offer"]
            assert offers and {m["id"] for m in offers} == {offers[0]["id"]}, offers
            shown = _shown(ws)
            assert shown and shown["action"] == "save", offers
            ws.q.put_nowait({"t": "cred_reply", "id": offers[0]["id"], "choice": "save"})
            saved = await _until(lambda: next((m for m in ws.sent if m.get("t") == "cred_saved"), None))
            assert saved and saved["ok"], (saved, [m for m in ws.sent if str(m.get("t", "")).startswith("cred")])
        finally:
            await _end(ws, s)

    asyncio.run(asyncio.wait_for(go(), 150))
    (e,) = v.entries.values()
    assert (e["username"], e["password"]) == ("owner@acme.example", "Sample-New-Value-9")


# --- the watcher, without a browser (BUG-M1) -------------------------------
def _watch(vault, scope=(12, REQ, "acme_web")):
    sent: list[dict] = []

    async def send(m):
        sent.append(m)
    return pc.CredentialWatcher(REQ, send, vault_mod=vault, scope=scope), sent


URL = "https://acme.example/login"


def test_the_same_login_captured_twice_keeps_one_id_and_sends_once():
    v = FakeVault()

    async def go():
        w, sent = _watch(v)
        a = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "p-1"})
        b = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "p-1"})
        return a, b, sent
    a, b, sent = asyncio.run(go())
    assert a["id"] == b["id"]
    assert len([m for m in sent if m.get("t") == "cred_offer"]) == 1


def test_an_older_id_saves_the_newer_password_for_the_same_account():
    v = FakeVault()

    async def go():
        w, _ = _watch(v)
        a = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "old-typo"})
        b = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "new-real"})
        c = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "newest"})
        first = await w.reply(a["id"], "save")     # the bar still held the first id
        again = await w.reply(b["id"], "save")     # a queued copy of the middle one
        return a, b, c, first, again
    a, b, c, first, again = asyncio.run(go())
    assert len({a["id"], b["id"], c["id"]}) == 3
    assert first["ok"] is True and first.get("error") is None
    assert again["ok"] is True and again["entry_id"] == first["entry_id"]
    (e,) = v.entries.values()
    assert (e["username"], e["password"]) == ("owner@r.x", "newest")


def test_an_older_id_never_saves_a_different_account():
    v = FakeVault()

    async def go():
        w, sent = _watch(v)
        a = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "p-1"})
        b = await w.handle(URL, {"kind": "login", "username": "someone@r.x", "password": "p-2"})
        sent.clear()
        res = await w.reply(a["id"], "save")
        return b, res, sent
    b, res, sent = asyncio.run(go())
    assert res["ok"] is False and res["error"] == "expired"
    assert v.entries == {}
    # The live prompt (the other account) is shown again for an explicit tap.
    assert [m["id"] for m in sent if m.get("t") == "cred_offer"] == [b["id"]]


def test_the_aliases_die_with_a_real_close_and_hold_no_secret():
    v = FakeVault()
    scope = (12, REQ, "acme_web")

    async def go():
        w, _ = _watch(v, scope)
        a = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "s3cr3t-A"})
        await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "s3cr3t-B"})
        st = pc._STATES[(REQ, scope)]
        assert a["id"] in st.superseded
        assert "s3cr3t" not in repr(st.superseded)
        w.drop(keep=False)
        w2, _ = _watch(v, scope)
        return await w2.reply(a["id"], "save")
    assert asyncio.run(go())["error"] == "expired"
    assert v.entries == {}


def test_a_blank_username_prompt_never_saves_a_named_account():
    """Cold review: a password-only capture, then another account."""
    v = FakeVault()

    async def go():
        w, sent = _watch(v)
        a = await w.handle(URL, {"kind": "login", "username": "", "password": "p-1"})
        b = await w.handle(URL, {"kind": "login", "username": "someone@r.x", "password": "p-2"})
        sent.clear()
        return b, await w.reply(a["id"], "save"), sent
    b, res, sent = asyncio.run(go())
    assert res["error"] == "expired" and v.entries == {}
    assert [m["id"] for m in sent if m.get("t") == "cred_offer"] == [b["id"]]


def test_a_save_tap_never_lands_as_an_update_of_a_stored_entry():
    """Cold review: a plain save replaced by an update must not follow."""
    v = FakeVault()
    v.add_entry("Acme App", "login", url="https://acme.example", username="owner@r.x",
                password="stored", owner=REQ)

    async def go():
        w, _ = _watch(v)
        a = await w.handle(URL, {"kind": "login", "username": "owner@r.x", "password": "p-1"})
        return a, w
    a, w = asyncio.run(go())
    st = next(iter(pc._STATES.values()))
    # Forge the shape: A was offered as a save, its replacement is an update.
    oid = a["id"]
    st.offers[oid]["action"] = "update"
    st.superseded["old-save"] = (oid, time.time(), "owner@r.x", "save")
    res = asyncio.run(w.reply("old-save", "save"))
    assert res["error"] == "expired"
    assert v.entries["1"]["password"] == "stored"
