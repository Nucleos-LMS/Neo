"""Neo steers a CONNECT session, and the pane fills cards.

1. A connect-card sign-in (platform != web) is registered for its task the
   same way the web pane is: ``pane_status`` sees it, ``pane_act`` drives it
   behind the same human wheel (409 human_driving until "Let Neo drive"),
   scoped to the requester's own token.
2. Card autofill: a checkout page's card fields are detected — autocomplete
   cc-* in the main frame AND label-only fields inside a same-origin iframe —
   the pane is told ``payment``, and a fill (the human's tap over the socket,
   or a turn's ``vault_card_fill``) types number/exp/cvc/name/zip
   SERVER-SIDE and answers booleans only: no PAN, CVC or expiry in any
   response. It never submits.

Real Chromium on local fixture pages; only the human's half of the socket
and the vault store are fakes.
"""
import asyncio
import http.server
import json
import pathlib
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import FastAPI, WebSocketDisconnect  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import turn_auth, vault_card  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.routes import vault as vr  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
TASK = 3895
PAN = "4242424242424242"
CVC = "917"
CARD = {"id": "55", "kind": "card", "owner": REQ, "label": "Test Visa",
        "card_number": PAN, "brand": "visa", "exp_month": "7", "exp_year": "2031",
        "cvv": CVC, "cardholder": "Avery Blake", "billing_zip": "10001"}

CARD_FRAME = (b'<html><body><form>'
              b'<label for="a">Card number</label><input id="a" name="a">'
              b'<label for="b">Expiration (MM/YY)</label><input id="b" name="b">'
              b'<label for="c">Security code</label><input id="c" name="c">'
              b'</form></body></html>')
PAGES = {
    "/login": b'<html><head><title>Acme sign in</title></head><body><h1>Acme</h1>'
              b'<form><label for="u">Email</label><input id="u" name="u">'
              b'<input type="password" name="p"></form></body></html>',
    "/pay": b'<html><head><title>Checkout</title></head><body><h1>Pay</h1>'
            b'<form id="f"><input autocomplete="cc-name" id="nm">'
            b'<input autocomplete="postal-code" id="zip" name="zip">'
            b'<iframe src="/cardframe" style="width:400px;height:200px"></iframe>'
            b'<button id="pay" type="button" onclick="document.title=\'PAID\'">Place order</button>'
            b'</form></body></html>',
    "/cardframe": CARD_FRAME,
    "/blocked": b'<html><body><h1>Pay</h1>'
                b'<iframe title="Secure card payment input frame" '
                b'src="http://js.stripe.invalid/elements-inner-card" '
                b'style="width:400px;height:120px"></iframe></body></html>',
    "/plain": b'<html><body><form><label>Zip</label><input name="zip"></form></body></html>',
}


class _Store:
    def __init__(self, role="super_admin"):
        self.role = role

    def get_user(self, email):
        return {"id": 1, "email": email, "role": self.role}

    def log_turn_audit(self, *a, **k):
        pass


class _FakeVault:
    def __init__(self):
        self.entries = {
            "55": dict(CARD),
            "78": {"id": "78", "kind": "login", "owner": REQ,
                   "username": "owner@example.com", "password": "pw-secret"},
            "66": dict(CARD, id="66", owner="other@example.com"),
        }
        self.revealed: list[str] = []

    def is_provisioned(self):
        return True

    def get_entry_safe(self, eid):
        e = self.entries.get(str(eid))
        if not e:
            return None
        out = {"id": e["id"], "kind": e["kind"], "owner": e["owner"]}
        if e.get("url"):
            out["url"] = e["url"]   # where it may fill
        return out

    def owned_by(self, e, owner, owner_is_primary=False):
        return (e.get("owner") or "") == (owner or "")

    def reveal(self, eid):
        self.revealed.append(str(eid))
        return dict(self.entries[str(eid)])


class _PaneWS:
    def __init__(self, app=None):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.ready = asyncio.Event()
        self.asked = asyncio.Event()
        self.got = asyncio.Event()
        self.app = app

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") != "frame":
            self.sent.append(m)
            self.got.set()
        if m.get("t") == "ready":
            self.ready.set()
        if m.get("t") == "control_request":
            self.asked.set()

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)

    async def wait_for(self, pred, secs=20):
        end = asyncio.get_event_loop().time() + secs
        while True:
            hit = next((m for m in self.sent if pred(m)), None)
            if hit is not None:
                return hit
            if asyncio.get_event_loop().time() > end:
                raise AssertionError(f"never got it; saw {[m.get('t') for m in self.sent]}")
            self.got.clear()
            try:
                await asyncio.wait_for(self.got.wait(), 0.5)
            except asyncio.TimeoutError:
                pass


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(self.path.split("?")[0], PAGES["/login"])
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def vault(monkeypatch):
    v = _FakeVault()
    monkeypatch.setattr(vr, "_vault_module", lambda: v)
    return v


def _app(role="super_admin"):
    app = FastAPI()
    app.include_router(bs.router)
    app.add_middleware(turn_auth.TurnTokenAuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="test-only")
    app.state.store = _Store(role)
    return app


def _no_secret(payload) -> None:
    s = json.dumps(payload)
    for bad in (PAN, PAN[-12:], CVC, "2031", "07/31", "pw-secret"):
        assert bad not in s, f"secret material {bad!r} leaked: {s}"


# --------------------------------------------------------------------------
# field detection + fill, straight against vault_card (no session)
# --------------------------------------------------------------------------

def _with_page(site, path, fn):
    pw_api = pytest.importorskip("playwright.async_api")

    async def go():
        pw = await pw_api.async_playwright().start()
        try:
            try:
                b = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
            except Exception:  # noqa: BLE001
                pytest.skip("chromium unavailable")
            page = await b.new_page()
            await page.goto(site + path, wait_until="load")
            return await fn(page)
        finally:
            await pw.stop()
    return asyncio.run(go())


def test_detects_card_fields_in_main_frame_and_same_origin_iframe(site):
    async def fn(page):
        return vault_card.public_state(await vault_card.scan(page))
    st = _with_page(site, "/pay", fn)
    assert st["has"] is True
    assert {"number", "exp", "cvc", "name", "zip"} <= set(st["fields"])
    assert st["unreachable"] == []


def test_a_lone_zip_box_is_not_a_checkout(site):
    async def fn(page):
        return vault_card.public_state(await vault_card.scan(page))
    st = _with_page(site, "/plain", fn)
    assert st == {"has": False, "fields": [], "unreachable": []}


def test_a_cross_origin_payment_frame_is_named_not_silently_skipped(site):
    async def fn(page):
        st = vault_card.public_state(await vault_card.scan(page))
        res = await vault_card.fill(page, dict(CARD))
        return st, res
    st, res = _with_page(site, "/blocked", fn)
    assert st["has"] is True and st["unreachable"] == ["js.stripe.invalid"]
    assert res["ok"] is False and res["error"] == "unreachable_frame"
    assert res["unreachable"] == ["js.stripe.invalid"]


def test_fill_types_every_field_returns_booleans_and_never_pays(site):
    async def fn(page):
        res = await vault_card.fill(page, dict(CARD))
        inner = next(f for f in page.frames if f.url.endswith("/cardframe"))
        vals = {
            "number": await inner.input_value("#a"),
            "exp": await inner.input_value("#b"),
            "cvc": await inner.input_value("#c"),
            "name": await page.input_value("#nm"),
            "zip": await page.input_value("#zip"),
            "title": await page.title(),
        }
        return res, vals
    res, vals = _with_page(site, "/pay", fn)
    assert vals == {"number": PAN, "exp": "07/31", "cvc": CVC,
                    "name": "Avery Blake", "zip": "10001", "title": "Checkout"}
    assert res["ok"] is True
    assert res["filled"] == {"number": True, "exp": True, "cvc": True,
                             "name": True, "zip": True}
    _no_secret(res)


def test_a_login_entry_is_not_a_card(site):
    async def fn(page):
        return await vault_card.fill(page, {"kind": "login", "password": "pw-secret"})
    res = _with_page(site, "/pay", fn)
    assert res["ok"] is False and res["error"] == "not_a_card"


# --------------------------------------------------------------------------
# who may fill what
# --------------------------------------------------------------------------

def test_card_entry_gate(vault):
    app = SimpleNamespace(state=SimpleNamespace(store=_Store()))
    assert bs._requester_card_entry(app, REQ, "55") == ("55", None)
    assert bs._requester_card_entry(app, REQ, "66") == (None, "no_entry")   # someone else's
    assert bs._requester_card_entry(app, REQ, "78") == (None, "not_a_card")  # a login
    assert bs._requester_card_entry(app, REQ, "") == (None, "no_entry")
    assert bs._requester_card_entry(app, None, "55") == (None, "not_signed_in")
    guest = SimpleNamespace(state=SimpleNamespace(store=_Store("guest")))
    assert bs._requester_card_entry(guest, REQ, "55") == (None, "guest_no_vault")
    assert vault.revealed == []   # gating never reads plaintext


# --------------------------------------------------------------------------
# end to end: the pane offers + fills; a turn fills; a connect session steers
# --------------------------------------------------------------------------

def _common(monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 0.3)
    for reg in (bs._PANE_DRIVERS, bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANES,
                bs._PARKED, bs._LIVE_PANES):
        reg.clear()


def _run(platform, sb, start, body, app):
    async def go():
        pane = _PaneWS(app)
        sess = asyncio.create_task(bs._run_session(
            pane, platform, sb, TASK, requester=REQ, start_url=start))
        try:
            await asyncio.wait_for(pane.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            sess.cancel()
            pytest.skip("chromium unavailable")
        try:
            await body(pane)
        finally:
            pane.q.put_nowait({"t": "close"})
            done, _ = await asyncio.wait({sess}, timeout=3)
            if not done:
                # The X while Neo holds the wheel only detaches the viewer;
                # ending the session is the explicit stop.
                await bs.close_pane(TASK, REQ)
            try:
                await asyncio.wait_for(sess, 30)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                sess.cancel()
    asyncio.run(go())


def test_pane_offers_and_fills_a_card_and_a_turn_can_too(monkeypatch, site, vault):
    httpx = pytest.importorskip("httpx")
    _common(monkeypatch)
    app = _app()
    tok = tp.mint(TASK, REQ)
    # A turn fills a card only on the site the card is pinned to.
    vault.entries["55"]["url"] = site

    async def body(pane):
        pay = await pane.wait_for(lambda m: m.get("t") == "payment" and m.get("has"))
        assert {"number", "exp", "cvc"} <= set(pay["fields"])
        # The human taps "Fill card" — over the socket, entry id in, booleans out.
        pane.q.put_nowait({"t": "vault_card_fill", "entry_id": "55"})
        res = await pane.wait_for(lambda m: m.get("t") == "card_fill_result")
        assert res["ok"] is True and all(res["filled"].values()), res
        # Someone else's card from this socket: refused, nothing revealed.
        n = len(vault.revealed)
        pane.q.put_nowait({"t": "vault_card_fill", "entry_id": "66"})
        bad = await pane.wait_for(lambda m: m.get("t") == "card_fill_result"
                                  and m.get("error") == "no_entry")
        assert bad["ok"] is False and len(vault.revealed) == n

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            H = {"X-Neo-Turn-Token": tok}
            url = f"/api/browser-pane/{TASK}/act"
            pane.q.put_nowait({"t": "control", "who": "neo"})
            for _ in range(50):
                r = await c.post(url, headers=H, json={"action": "vault_card_fill",
                                                       "entry_id": "55"})
                if r.status_code != 409:
                    break
                await asyncio.sleep(0.1)
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True and all(r.json()["filled"].values())
            _no_secret(r.json())
            # A login id is not a card; someone else's card is not found.
            r2 = await c.post(url, headers=H, json={"action": "vault_card_fill", "entry_id": "78"})
            assert r2.status_code == 400 and r2.json()["error"] == "not_a_card"
            r3 = await c.post(url, headers=H, json={"action": "vault_card_fill", "entry_id": "66"})
            assert r3.status_code == 404
            r4 = await c.post(url, headers=H, json={"action": "read"})
            assert r4.json().get("title") == "Checkout"   # never pressed Place order
        _no_secret([m for m in pane.sent])

    _run(bs.WEB_PLATFORM, None, site + "/pay", body, app)


def test_a_turn_sees_and_steers_a_connect_session(monkeypatch, site, vault):
    httpx = pytest.importorskip("httpx")
    _common(monkeypatch)
    app = _app()
    tok = tp.mint(TASK, REQ)
    other = tp.mint(TASK, "intruder@example.com")
    sb = SimpleNamespace(PLATFORMS={"acme": {"label": "Acme", "login_url": site + "/login"}})

    async def body(pane):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            H = {"X-Neo-Turn-Token": tok}
            url = f"/api/browser-pane/{TASK}/act"
            for _ in range(100):
                st = await c.get(f"/api/browser-pane/{TASK}", headers=H)
                if st.json().get("drivable"):
                    break
                await asyncio.sleep(0.1)
            assert st.status_code == 200, st.text
            assert st.json()["open"] is True and st.json()["drivable"] is True
            assert st.json()["sessions"] == ["acme"]
            # Not yours: no such pane.
            r = await c.post(url, json={"action": "read", "platform": "acme"},
                             headers={"X-Neo-Turn-Token": other})
            assert r.status_code == 404 and r.json()["error"] == "no_pane"
            # A platform with no session in this task: no such pane either.
            r = await c.post(url, json={"action": "read", "platform": "web"}, headers=H)
            assert r.status_code == 404
            # The human is driving the sign-in: refused, and the window is asked.
            r = await c.post(url, headers=H, json={"action": "read", "platform": "acme",
                                                   "why": "finish the sign-in"})
            assert r.status_code == 409 and r.json()["error"] == "human_driving"
            ask = next(m for m in pane.sent if m["t"] == "control_request")
            assert ask["why"] == "finish the sign-in"
            pane.asked.clear()

            async def tap():
                await pane.asked.wait()
                pane.q.put_nowait({"t": "control", "who": "neo"})
            tapper = asyncio.create_task(tap())
            r = await c.post(url, headers=H, json={"action": "type", "selector": "#u",
                                                   "text": "owner@example.com",
                                                   "platform": "acme",
                                                   "wait_for_control": 20})
            await tapper
            assert r.status_code == 200, r.text
            r = await c.post(url, headers=H, json={"action": "read"})
            assert r.status_code == 200 and "Acme" in r.json()["text"]
            assert {"t": "driver", "who": "neo", "what": "type"} in pane.sent

    _run("acme", sb, None, body, app)
