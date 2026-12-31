"""A save prompt survives the phone's socket dropping.

The bug: someone signed in to a site in the right-pane browser on a phone, the
save bar appeared, they tapped Save and got "That prompt expired". iOS kills the pane's
websocket whenever the app is backgrounded; the reconnect built a fresh
CredentialWatcher, and the old socket's teardown had wiped the offers, so the
id the Save bar still carried was unknown, and no save
could land from a phone.

Now the offers belong to the PANE (scope = pane key): a dropped socket keeps
them for the reconnect, which re-sends the pending prompt under the same id;
a real close still forgets every plaintext at once.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import pathlib
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web import pane_credentials as pc  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_pane_credentials import FakeVault  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
KEY = "JBSWY3DPEHPK3PXP" * 2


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


def _w(vault, scope, requester=REQ):
    sent: list[dict] = []

    async def send(m):
        sent.append(m)
    return pc.CredentialWatcher(requester, send, vault_mod=vault, scope=scope), sent


LOGIN = {"kind": "login", "username": "owneruser", "password": "gh-pass-1"}


# --- the watcher ----------------------------------------------------------

def test_without_a_scope_a_new_socket_cannot_answer_the_old_prompt():
    """The bug as it was: per-socket offers."""
    v = FakeVault()

    async def go():
        a, _ = _w(v, None)
        o = await a.handle("https://github.com/session", LOGIN)
        a.drop(keep=True)
        b, _ = _w(v, None)
        return await b.reply(o["id"], "save")
    assert asyncio.run(go())["error"] == "expired"
    assert v.entries == {}


def test_save_tapped_after_a_reconnect_lands_in_the_vault():
    v = FakeVault()

    async def go():
        a, _ = _w(v, (3922, REQ))
        o = await a.handle("https://github.com/session", LOGIN)
        a.drop(keep=True)                      # the phone backgrounds
        b, sent_b = _w(v, (3922, REQ))        # ... and comes back
        again = await b.resume()
        assert again and again["id"] == o["id"] and again["action"] == "save"
        assert sent_b == [again]
        assert "gh-pass-1" not in json.dumps(sent_b)
        return await b.reply(o["id"], "save")
    r = asyncio.run(go())
    assert r["ok"] and r["choice"] == "save"
    (e,) = v.entries.values()
    assert (e["owner"], e["username"], e["password"], e["url"]) == (
        REQ, "owneruser", "gh-pass-1", "https://github.com")


def test_a_pending_key_rides_along_after_the_reconnect():
    v = FakeVault()

    async def go():
        a, _ = _w(v, (5, REQ))
        a.auto_totp = False
        await a.handle("https://github.com/session", LOGIN)
        await a.handle("https://github.com/settings/2fa", {"kind": "totp", "secret": KEY})
        a.drop(keep=True)
        b, _ = _w(v, (5, REQ))
        again = await b.resume()
        assert again["action"] == "save" and again["with_totp"] is True
        return await b.reply(again["id"], "save")
    assert asyncio.run(go())["with_totp"]
    (e,) = v.entries.values()
    assert e["totp_secret"] == KEY


def test_a_real_close_forgets_the_plaintext():
    v = FakeVault()

    async def go():
        a, _ = _w(v, (3922, REQ))
        o = await a.handle("https://github.com/session", LOGIN)
        a.drop(keep=False)                     # the pane's X / a finished sign-in
        assert (REQ, (3922, REQ)) not in pc._STATES
        b, sent_b = _w(v, (3922, REQ))
        assert await b.resume() is None and sent_b == []
        return await b.reply(o["id"], "save")
    assert asyncio.run(go())["error"] == "expired"
    assert v.entries == {}


def test_another_requester_on_the_same_pane_key_shares_nothing():
    v = FakeVault()

    async def go():
        a, _ = _w(v, (3922,))
        o = await a.handle("https://github.com/session", LOGIN)
        a.drop(keep=True)
        b, sent_b = _w(v, (3922,), requester="intruder@example.com")
        assert await b.resume() is None and sent_b == []
        return await b.reply(o["id"], "save")
    assert asyncio.run(go())["error"] == "expired"


def test_an_abandoned_pane_is_purged_after_the_ttl(monkeypatch):
    v = FakeVault()

    async def go():
        a, _ = _w(v, (9, REQ))
        o = await a.handle("https://github.com/session", LOGIN)
        a.drop(keep=True)
        return o
    o = asyncio.run(go())
    st = pc._STATES[(REQ, (9, REQ))]
    real = time.time
    monkeypatch.setattr(pc.time, "time", lambda: real() + pc.OFFER_TTL + 5)
    _w(v, (10, REQ))                           # any new pane runs the purge
    assert (REQ, (9, REQ)) not in pc._STATES
    assert st.offers == {} and o["id"] not in st.offers


# --- the real route: drop the socket between the prompt and the tap --------

class _WS:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        self.sent.append(m)
        if m.get("t") == "ready":
            self.ready.set()

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)


FORM = (b'<html><body><h1>Sign in to GitHub</h1>'
        b'<form onsubmit="event.preventDefault()">'
        b'<input id="login" name="login" autocomplete="username">'
        b'<input id="pw" type="password" name="password">'
        b'<button type="submit">Sign in</button></form></body></html>')


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(FORM)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/login"
    srv.shutdown()


async def _until(pred, secs=15.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        await asyncio.sleep(0.05)
    return None


def test_phone_backgrounds_between_the_prompt_and_the_save_tap(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    v = FakeVault()
    monkeypatch.setattr(pc.CredentialWatcher, "_v", lambda self: v)

    async def go():
        ws1 = _WS()
        s1 = asyncio.create_task(bs._run_session(ws1, bs.WEB_PLATFORM, None, 3922,
                                                 requester=REQ, start_url=site))
        try:
            await asyncio.wait_for(ws1.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            s1.cancel()
            pytest.skip("chromium unavailable")
        ws1.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.sleep(0.2)
        act = bs._PANE_DRIVERS[3922]["act"]
        for sel, txt in (("#login", "owneruser"), ("#pw", "gh-pass-1")):
            code, out = await act({"action": "type", "selector": sel, "text": txt})
            assert code == 200, out
        code, out = await act({"action": "key", "key": "Enter"})
        assert code == 200, out
        offer = await _until(lambda: next((m for m in ws1.sent if m.get("t") == "cred_offer"), None))
        assert offer and offer["action"] == "save" and offer["username"] == "owneruser"

        # iOS backgrounds the app: the socket just drops, prompt still on screen.
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)

        ws2 = _WS()
        s2 = asyncio.create_task(bs._run_session(ws2, bs.WEB_PLATFORM, None, 3922,
                                                 requester=REQ, start_url=site))
        try:
            await _second_socket(ws1, ws2, s2, offer)
        finally:
            # A failed assert must FAIL, not hang the gate on a live session.
            if not s2.done():
                ws2.q.put_nowait({"t": "close"})
                ws2.q.put_nowait(None)
                try:
                    await asyncio.wait_for(s2, 20)
                except BaseException:  # noqa: BLE001
                    s2.cancel()
        assert (REQ, (3922, REQ)) not in pc._STATES, "an explicit close forgets it"

    async def _second_socket(ws1, ws2, s2, offer):
        await asyncio.wait_for(ws2.ready.wait(), 60)
        again = await _until(lambda: next((m for m in ws2.sent if m.get("t") == "cred_offer"), None))
        assert again and again["id"] == offer["id"], "the reconnect re-shows the same prompt"

        ws2.q.put_nowait({"t": "cred_reply", "id": offer["id"], "choice": "save"})
        saved = await _until(lambda: next((m for m in ws2.sent if m.get("t") == "cred_saved"), None))
        assert saved and saved["ok"], saved
        assert "gh-pass-1" not in json.dumps(ws1.sent + ws2.sent)

        # A second copy of the same tap (double tap in the gap,
        # queued copy flushed on open) gets the SAME success, not "expired".
        ws2.q.put_nowait({"t": "cred_reply", "id": offer["id"], "choice": "save"})
        both = await _until(lambda: (lambda xs: xs if len(xs) >= 2 else None)(
            [m for m in ws2.sent if m.get("t") == "cred_saved"]))
        assert both and both[1]["ok"] and both[1].get("error") is None, both
        assert both[1]["entry_id"] == saved["entry_id"]

        # The phone drops again; the next socket has no prompt to re-show and
        # says so, so a Save bar still on screen clears (cred_none).
        ws2.q.put_nowait(None)
        await asyncio.wait_for(s2, 30)
        ws3 = _WS()
        s3 = asyncio.create_task(bs._run_session(ws3, bs.WEB_PLATFORM, None, 3922,
                                                 requester=REQ, start_url=site))
        try:
            await asyncio.wait_for(ws3.ready.wait(), 60)
            none = await _until(lambda: next((m for m in ws3.sent if m.get("t") == "cred_none"), None))
            assert none, [m.get("t") for m in ws3.sent]
            assert not any(m.get("t") == "cred_offer" for m in ws3.sent)
            # Neo held the wheel through both drops: still does.
            ready = next(m for m in ws3.sent if m.get("t") == "ready")
            assert ready["control"] == "neo", ready
        finally:
            # The human takes the wheel, then closes the pane (an X while Neo
            # drives would only detach the viewer).
            ws3.q.put_nowait({"t": "control", "who": "you"})
            await _until(lambda: (bs._PANES.get(3922) or {}).get("control") == "you", 10)
            ws3.q.put_nowait({"t": "close"})
            try:
                await asyncio.wait_for(s3, 30)
            except BaseException:  # noqa: BLE001
                s3.cancel()

    async def bounded():
        await asyncio.wait_for(go(), 150)
    asyncio.run(bounded())
    (e,) = v.entries.values()
    assert (e["owner"], e["username"], e["password"]) == (REQ, "owneruser", "gh-pass-1")


# --- a second answer to the same prompt -------------------------------------

def test_a_repeated_save_for_the_same_id_returns_the_original_success():
    """One sign-in: the entry was written by the first Save; a
    second copy of the same answer (a double tap during the reconnect gap, a
    queued tap flushed on open) found no offer and said "expired", which the
    pane drew over the success. The repeat now gets the original answer and
    the vault is written exactly once."""
    v = FakeVault()
    scope = (12, REQ, "acme_hosting_web")

    async def go():
        a, _ = _w(v, scope)
        o = await a.handle("https://panel.acme-hosting.example/login",
                           {"kind": "login", "username": "owner", "password": "dh-1"})
        a.drop(keep=True)            # socket B dies at the restore failure
        c, _ = _w(v, scope)          # socket C: both copies of the tap land here
        first = await c.reply(o["id"], "save")
        second = await c.reply(o["id"], "save")
        d, _ = _w(v, scope)          # or a second mounted pane on the same key
        third = await d.reply(o["id"], "save")
        return first, second, third
    first, second, third = asyncio.run(go())
    assert first["ok"] and first["choice"] == "save"
    for r in (second, third):
        assert r["ok"] is True, r
        assert r.get("error") is None
        assert r["entry_id"] == first["entry_id"] and r["label"] == first["label"]
        assert "password" not in r
    assert len(v.entries) == 1


def test_the_remembered_answer_holds_no_secret_and_dies_with_a_real_close():
    v = FakeVault()
    scope = (12, REQ, "acme_hosting_web")

    async def go():
        a, _ = _w(v, scope)
        o = await a.handle("https://panel.acme-hosting.example/login",
                           {"kind": "login", "username": "owner", "password": "dh-secret-9"})
        await a.reply(o["id"], "save")
        st = pc._STATES[(REQ, scope)]
        assert "dh-secret-9" not in repr(st.answered)
        a.drop(keep=False)
        b, _ = _w(v, scope)
        return await b.reply(o["id"], "save")
    assert asyncio.run(go())["error"] == "expired"


def test_an_unknown_id_still_answers_expired():
    v = FakeVault()

    async def go():
        a, _ = _w(v, (1, REQ, "x"))
        return await a.reply("nope", "save")
    assert asyncio.run(go())["error"] == "expired"
