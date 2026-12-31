"""The pane shows the THREAD's tab, by id — never a guess.

The browser a thread opens and the one it uses must never differ. The pane used to
pick a tab by guessing (the last same-domain page, or one whose URL equalled
the link): on the human's real Chrome that was routinely THEIR tab, or a
sibling the thread never meant (bugs/browser-card-opens-wrong-tab.md,
bugs/bridge-automation-hijacks-active-tab.md).

Now every tab the thread opens or adopts is recorded by its CDP target id;
the pane binds to that id, a gone tab is SAID to be gone and replaced by a
new task tab (never a sibling), a thread may own many tabs and choose
between them, and a dead hand closes any it stops touching for 3h.

Real Chromium throughout; the "Mac" is a second real Chromium behind a
DevTools port, standing in for the bridge Chrome.
"""
import asyncio
import http.server
import json
import pathlib
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S, cancel_leftover_tasks

REQ = "owner@example.com"
OTHER = "intruder@example.com"
NAMED = "shop.test"         # the same local site by a name: 127.0.0.1 counts as Neo itself
PAGES = {
    "/checkout": b'<html><head><title>Checkout</title></head><body>'
                 b'<input id="addr" name="addr"></body></html>',
    "/billing": b'<html><head><title>Billing</title></head><body>'
                b'<input id="card" name="card"></body></html>',
    "/login": b'<html><head><title>Sign in</title></head><body><form>'
              b'<input id="u" type="email" name="loginfmt" autocomplete="username">'
              b'<input id="p" type="password" name="passwd" autocomplete="current-password">'
              b'</form></body></html>',
}


def _clear():
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._LAST_FRAME):
        d.clear()
    tabs.clear()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    _clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    monkeypatch.delenv("BROWSER_PANE_DEAD_HAND_SECS", raising=False)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    yield
    _clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(self.path.split("?")[0], PAGES["/checkout"])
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


class _WS:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()
        self.t0 = time.monotonic()
        self.first_frame: float | None = None
        self.first_cached: float | None = None

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") == "frame":
            now = time.monotonic() - self.t0
            if m.get("cached"):
                self.first_cached = self.first_cached or now
            else:
                self.first_frame = self.first_frame or now
            return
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

    def of(self, t):
        return [m for m in self.sent if m.get("t") == t]


class _Req:
    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)


async def _act(task, who, body):
    r = await bs.browser_pane_act(_Req(who, body), task)
    return r.status_code, json.loads(r.body)


async def _status(task, who):
    r = await bs.browser_pane_status(_Req(who), task)
    return json.loads(r.body)


async def _open(task, url, **kw):
    ws = _WS()
    run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                              requester=REQ, start_url=url, **kw))
    try:
        await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
    except asyncio.TimeoutError:
        run.cancel()
        pytest.skip("chromium unavailable")
    for _ in range(200):
        if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
            break
        await asyncio.sleep(0.05)
    return ws, run


async def _settle_headless():
    for t in list(bs._HEADLESS_TASKS):
        try:
            await asyncio.wait_for(t, 30)
        except Exception:  # noqa: BLE001
            pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Devices:
    def cdp_headers(self, *a, **k):
        return {}

    def remember_pick(self, *a, **k):
        pass


class _Mac:
    """A real Chromium with a DevTools port: the human's Chrome."""

    def __init__(self, pw, port):
        self.pw, self.port = pw, port

    async def start(self):
        self.browser = await self.pw.chromium.launch(
            args=[f"--remote-debugging-port={self.port}",
                  f"--host-resolver-rules=MAP {NAMED} 127.0.0.1"])
        self.cdp = await self.pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        return self

    def pages(self):
        return [p for c in self.cdp.contexts for p in c.pages]

    async def human_tab(self, url):
        """A tab the HUMAN has open (their active tab, same site)."""
        ctx = self.cdp.contexts[0]
        p = await ctx.new_page()
        await p.goto(url)
        await p.bring_to_front()
        return p, await bs._target_id_of(ctx, p)

    async def page_for(self, tid):
        for c in self.cdp.contexts:
            p = await bs._page_by_target(c, tid)
            if p is not None:
                return p
        return None


def _desktop(monkeypatch):
    pa = pytest.importorskip("playwright.async_api")
    port = _free_port()
    dev = {"cdp_url": f"http://127.0.0.1:{port}", "device_id": "mac-1",
           "label": "Mac", "bridge_ready": True}
    monkeypatch.setattr(bs, "_device_for",
                        lambda r, rt="auto", **_k: dev if r == REQ and rt in ("auto", "mac-1") else None)
    monkeypatch.setattr(bs, "_devices", lambda: _Devices())
    return pa, port


def _run_desktop(monkeypatch, body):
    pa, port = _desktop(monkeypatch)

    async def go():
        pw = await pa.async_playwright().start()
        try:
            mac = await _Mac(pw, port).start()
        except Exception:  # noqa: BLE001
            await pw.stop()
            pytest.skip("chromium unavailable")
        try:
            await body(mac)
        finally:
            await _settle()
            for closing in (mac.browser.close, pw.stop):
                try:
                    await asyncio.wait_for(closing(), 10)
                except Exception:  # noqa: BLE001
                    pass
    asyncio.run(go())


async def _settle():
    """A failed assert leaves pane sessions running; closing a browser (or
    the loop) under them waits forever. Cancel them, bounded: a broken guard
    FAILS the test, it never hangs it."""
    await cancel_leftover_tasks(5)


def _run_server(go):
    async def wrapped():
        try:
            await go()
        finally:
            await _settle()
    asyncio.run(wrapped())


# --- binding by id --------------------------------------------------------------

def test_two_same_site_tabs_the_pane_binds_to_the_threads_own(monkeypatch, site):
    async def body(mac):
        task = 4001
        human, human_id = await mac.human_tab(site + "/checkout")
        ws1, s1 = await _open(task, site + "/checkout")
        st = await _status(task, REQ)
        mine = st["tab_id"]
        assert mine and mine != human_id, "the human's active same-URL tab is never reused"
        assert [t["id"] for t in st["tabs"]] == [mine]
        # Neo's step lands in ITS tab; the human's tab is untouched.
        ws1.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.sleep(0.2)
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
        assert code == 200 and out["title"] == "Billing", out
        assert human.url == site + "/checkout"
        # Park, then the HUMAN navigates their tab to the very URL Neo's tab
        # shows. A reconnect still binds by id, not by URL.
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        await human.goto(site + "/billing")
        # ...and opens ANOTHER /billing tab, newer than Neo's: a URL guess from
        # either end of the tab list lands on a human tab.
        human2, _ = await mac.human_tab(site + "/billing")
        ws2, s2 = await _open(task, site + "/checkout")
        assert (await _status(task, REQ))["tab_id"] == mine
        assert not ws2.of("notice") or not any(m.get("tab_gone") for m in ws2.of("notice"))
        # ...and a step after the reconnect lands in NEO's tab, not a human
        # tab that happens to show the same URL.
        ws2.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.sleep(0.2)
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/checkout"})
        assert code == 200, out
        assert (await mac.page_for(mine)).url == site + "/checkout"
        assert human.url == site + "/billing" and human2.url == site + "/billing"
        assert not human.is_closed()
        # A second thread tab the pane is NOT showing closes with the pane too.
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/login"})
        assert code == 200, out
        other = out["tab"]
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s2, 30)
        assert not human.is_closed() and not human2.is_closed(), \
            "closing the pane never closes the human's tabs"
        assert await mac.page_for(mine) is None, "the thread's own tab does close"
        assert await mac.page_for(other) is None, "and so does its unshown sibling"
        st = await _status(task, REQ)
        assert st["open"] is False and st.get("tabs", []) == [] and not st.get("tab_id")
    _run_desktop(monkeypatch, body)


def test_a_closed_target_gets_a_new_task_tab_and_says_so_never_a_sibling(monkeypatch, site):
    async def body(mac):
        task = 4002
        human, human_id = await mac.human_tab(site + "/checkout")
        ws1, s1 = await _open(task, site + "/checkout")
        gone = (await _status(task, REQ))["tab_id"]
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        # The human closes the thread's tab in Chrome while the pane is away.
        await (await mac.page_for(gone)).close()
        ws2, s2 = await _open(task, site + "/checkout")
        notes = [m for m in ws2.of("notice") if m.get("tab_gone")]
        assert notes and notes[0]["tab_gone"] == gone and "gone" in notes[0]["msg"]
        st = await _status(task, REQ)
        assert st["tab_id"] not in (gone, human_id), "a fresh task tab, not the human's"
        assert st["tab_gone"]["id"] == gone and st["tab_gone"]["why"] == "gone"
        assert [t["id"] for t in st["tabs"]] == [st["tab_id"]]
        assert human.url == site + "/checkout"
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s2, 30)
    _run_desktop(monkeypatch, body)


def test_a_handed_off_tab_is_what_the_pane_shows(monkeypatch, site):
    """A turn's bridge tab (sess.keep -> POST /tabs) is bound by id; a pane
    opened afterwards shows THAT tab, not a same-site one of the human's."""
    async def body(mac):
        task = 4003
        await mac.human_tab(site + "/login")
        ctx = mac.cdp.contexts[0]
        turn_tab = await ctx.new_page()
        await turn_tab.goto(site + "/login")
        tid = await bs._target_id_of(ctx, turn_tab)
        r = await bs.browser_pane_tab_register(_Req(REQ, {"target_id": tid, "url": turn_tab.url,
                                                           "device_id": "mac-1"}), task)
        assert r.status_code == 200
        # Another requester cannot claim the same target.
        r = await bs.browser_pane_tab_register(_Req(OTHER, {"target_id": tid}), task)
        assert r.status_code == 409
        r = await bs.browser_pane_tab_register(_Req(REQ, {"target_id": "../../x"}), task)
        assert r.status_code == 400
        # Nobody is watching: a step binds headless to THAT tab.
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200 and out.get("tab") in (None, tid), out
        assert (await _status(task, REQ))["tab_id"] == tid
        await _settle_headless()
        ws, s = await _open(task, site + "/login")
        assert (await _status(task, REQ))["tab_id"] == tid
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
        assert turn_tab.is_closed()
    _run_desktop(monkeypatch, body)


# --- many tabs, a chooser, a dead hand ---------------------------------------------

def test_a_thread_owns_many_tabs_lists_switches_and_closes_one(monkeypatch, site):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)

    async def go():
        task = 4004
        ws, s = await _open(task, site + "/checkout")
        a = (await _status(task, REQ))["tab_id"]
        # A second tab: opening it never moves what the human sees.
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/billing"})
        assert code == 200, out
        b = out["tab"]
        st = await _status(task, REQ)
        assert st["tab_id"] == a and {t["id"] for t in st["tabs"]} == {a, b}
        assert [t["active"] for t in st["tabs"] if t["id"] == a] == [True]
        assert ws.of("tabs")[-1]["tabs"][1]["id"] == b
        # A step in the background tab: no wheel (the human is on A).
        code, out = await _act(task, REQ, {"action": "read", "tab": b})
        assert code == 200 and out["tab"] == b and out["title"] == "Billing", out
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving", "A is still the human's"
        code, out = await _act(task, REQ, {"action": "read", "tab": a})
        assert code == 409 and out["error"] == "human_driving", \
            "naming the SHOWN tab is no way around the wheel"
        drv = bs._PANE_SESSIONS[(task, bs.WEB_PLATFORM)]
        code, out = await drv["act"]({"action": "read", "_tab": a})
        assert code == 409 and out["error"] == "human_driving", \
            "nor is the driver's background flag pointed at the shown tab"
        # Not the thread's tab: refused, never guessed.
        code, out = await _act(task, REQ, {"action": "read", "tab": "NOPE1234"})
        assert code == 404 and out["error"] == "tab_unknown"
        code, out = await _act(task, OTHER, {"action": "read", "tab": b})
        assert code == 404
        # Switch: the pane now shows B.
        code, out = await _act(task, REQ, {"action": "switch", "tab": b})
        assert code == 200 and out["tab"] == b
        st = await _status(task, REQ)
        assert st["tab_id"] == b and st["current_tab"] == b
        assert ws.of("url")[-1]["url"] == site + "/billing"
        # The human's strip: switch back, then close B only.
        ws.q.put_nowait({"t": "switch_tab", "id": a})
        for _ in range(100):
            if (await _status(task, REQ))["tab_id"] == a:
                break
            await asyncio.sleep(0.05)
        assert (await _status(task, REQ))["tab_id"] == a
        r = await bs.browser_pane_tab_close(_Req(REQ), task, b)
        assert json.loads(r.body)["closed"] is True
        st = await _status(task, REQ)
        assert [t["id"] for t in st["tabs"]] == [a] and st["tab_id"] == a
        assert not s.done(), "closing one tab never closes its sibling's session"
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)


def test_the_dead_hand_closes_an_idle_tab_never_a_touched_sibling(monkeypatch, site, tmp_path):
    from neo.core import org_config
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    org_config.ensure_table()           # as on every install: Neo's own address can be read
    site = site.replace("127.0.0.1", NAMED)

    async def body(mac):
        task = 4005
        clock = {"t": 1_000_000.0}
        monkeypatch.setattr(tabs, "_now", lambda: clock["t"])
        human, _ = await mac.human_tab(site + "/checkout")
        ws, s = await _open(task, site + "/checkout")
        a = (await _status(task, REQ))["tab_id"]
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/billing"})
        assert code == 200, out
        b = out["tab"]
        # 2h59m: nothing closes.
        clock["t"] += 3 * 3600 - 60
        assert await bs._dead_hand_sweep() == 0
        # The thread keeps using A (a step); B sits untouched past 3h.
        ws.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.sleep(0.2)
        code, _ = await _act(task, REQ, {"action": "read"})
        assert code == 200
        clock["t"] += 120
        assert await bs._dead_hand_sweep() == 1
        st = await _status(task, REQ)
        assert [t["id"] for t in st["tabs"]] == [a]
        assert st["tab_gone"]["id"] == b and st["tab_gone"]["why"] == "dead_hand"
        assert await mac.page_for(b) is None and await mac.page_for(a) is not None
        assert not human.is_closed(), "the dead hand never touches a human tab"
        assert not s.done()
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_desktop(monkeypatch, body)


def test_a_status_read_is_a_touch(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(tabs, "_now", lambda: clock["t"])
    tabs.register(9, REQ, "TAB00001", runtime="desktop")
    clock["t"] = 3 * 3600 - 1
    asyncio.run(_status(9, REQ))
    clock["t"] = 3 * 3600 + 10
    assert tabs.expired() == []
    clock["t"] = 6 * 3600
    assert [r["id"] for _, r in tabs.expired()] == ["TAB00001"]


# --- the vault in each tab -----------------------------------------------------------

class _Vault:
    def __init__(self, url=""):
        self.revealed = []
        self.url = url

    def is_provisioned(self):
        return True

    def get_entry_safe(self, entry_id):
        # Redacted view, as the real vault returns it: the entry is pinned to
        # the site it fills, never a secret.
        return {"id": entry_id, "kind": "login", "url": self.url, "urls": []}

    def reveal(self, entry_id):
        self.revealed.append(entry_id)
        return {"kind": "login", "username": "owner@contoso.example", "password": "pw-not-real-123"}


def test_vault_fill_into_tab_b_while_a_is_current(monkeypatch, site):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    from neo.web.routes import vault as vr
    v = _Vault(url=site + "/login")
    monkeypatch.setattr(vr, "_vault_module", lambda: v)
    monkeypatch.setattr(vr, "_own_entry", lambda vault, eid, who: (
        {"id": eid, "kind": "login"} if who == REQ and eid == "E1" else None))
    # The pane's vault steps READ the entry, so they gate on _visible_entry
    # (owner or shared); stub it to the same answer.
    monkeypatch.setattr(vr, "_visible_entry", lambda vault, eid, who: (
        {"id": eid, "kind": "login"} if who == REQ and eid == "E1" else None))

    class _Store:
        def get_user(self, who):
            return {"role": "member"}

    class _App:
        class state:  # noqa: N801
            store = _Store()

    def req(who, b):
        r = _Req(who, b)
        r.app = _App()
        return r

    async def go():
        task = 4006
        ws, s = await _open(task, site + "/checkout")
        a = (await _status(task, REQ))["tab_id"]
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/login"})
        b = out["tab"]
        r = await bs.browser_pane_act(req(REQ, {"action": "vault_fill", "entry_id": "E1",
                                                "tab": b}), task)
        out = json.loads(r.body)
        assert r.status_code == 200, out
        assert out["filled_username"] is True and out["filled_password"] is True
        # Booleans only: no secret in the reply.
        assert "pw-not-real" not in r.body.decode() and "contoso" not in r.body.decode()
        # Filled in B; A (current, the human's) is still the one shown.
        st = await _status(task, REQ)
        assert st["tab_id"] == a
        code, _ = await _act(task, REQ, {"action": "read", "tab": b})
        assert code == 200
        # Another requester's entry / tab: refused before anything is read.
        r = await bs.browser_pane_act(req(REQ, {"action": "vault_fill", "entry_id": "E2",
                                                "tab": b}), task)
        assert r.status_code == 404 and json.loads(r.body)["error"] == "no_entry"
        r = await bs.browser_pane_act(req(OTHER, {"action": "vault_fill", "entry_id": "E1",
                                                  "tab": b}), task)
        assert r.status_code == 404
        # A caller can't smuggle the server-set keys.
        r = await bs.browser_pane_act(req(REQ, {"action": "read", "_tab": b}), task)
        assert r.status_code == 409, "a smuggled _tab is dropped: the step hits A (wheel)"
        assert v.revealed == ["E1"]
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)


@pytest.mark.parametrize("step", ["vault_fill", "vault_signin", "vault_otp", "vault_card_fill"])
def test_a_turn_never_puts_a_saved_login_into_neos_own_page(monkeypatch, site, step):
    """Signed in there it would be the person, and could say yes for them. The
    person's own click still fills it."""
    from neo.domain import browser_rule
    from neo.web.routes import vault as vr
    assert step in bs._VAULT_ACTIONS
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    v = _Vault(url=site + "/login")
    monkeypatch.setattr(vr, "_vault_module", lambda: v)
    for name in ("_own_entry", "_visible_entry"):
        monkeypatch.setattr(vr, name, lambda vault, eid, who: {
            "id": eid, "kind": "card" if step == "vault_card_fill" else "login", "has_totp": True})
    real = browser_rule.site
    monkeypatch.setattr(browser_rule, "site", lambda url: (
        browser_rule.SELF if str(url).startswith(site) else real(url)))
    filled = []

    async def fill(*a, **k):
        filled.append(a)
        return {"ok": True}
    monkeypatch.setattr(bs, "_pane_vault_step", fill)

    class _App:
        class state:  # noqa: N801
            store = type("S", (), {"get_user": lambda self, who: {"role": "super_admin"}})()

    async def go():
        task = 4016
        ws, s = await _open(task, site + "/checkout")
        _, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/login"})
        body = {"action": step, "entry_id": "E1", "tab": out["tab"]}
        for mark, n in (({"_turn_token": task}, 409), ({"_turn_token": 0}, 409),
                        ({}, 200)):
            r = _Req(REQ, body)
            r.app = _App()
            r.session["user"].update(mark)
            got = await bs.browser_pane_act(r, task)
            assert got.status_code == n, (mark, got.body)
            assert len(filled) == (n == 200), mark
            if n == 409:
                assert json.loads(got.body)["error"] == "neo_itself", got.body
        assert v.revealed == []
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)


def test_typing_never_clicks_a_page_that_came_up_after_the_answer(monkeypatch, site):
    """The page may move on between "you may act here" and the click that puts
    the cursor in the field; the new page can be Neo's own, with a button there."""
    from neo.domain import browser_rule
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setitem(PAGES, "/own", b'<button id="addr" onclick="document.title=\'PRESSED\'">Approve</button>')
    real_site, real_urls = browser_rule.site, browser_rule.page_urls
    monkeypatch.setattr(browser_rule, "site", lambda url: (
        browser_rule.SELF if "/own" in str(url) else real_site(url)))
    pages = []

    async def urls_then_move(page, cdp=None):
        got = await real_urls(page, cdp)
        if not pages:
            pages.append(page)
            await page.goto(site + "/own")
        return got
    monkeypatch.setattr(browser_rule, "page_urls", urls_then_move)

    class _App:
        class state:  # noqa: N801
            store = type("S", (), {"get_user": lambda self, who: {"role": "super_admin"}})()

    async def go():
        task = 4017
        ws, s = await _open(task, site + "/checkout")
        _, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/checkout"})
        r = _Req(REQ, {"action": "type", "selector": "#addr", "text": "x", "tab": out["tab"]})
        r.app = _App()
        r.session["user"]["_turn_token"] = task
        got = await bs.browser_pane_act(r, task)
        assert pages and pages[0].url.endswith("/own")
        assert await pages[0].title() != "PRESSED"
        assert got.status_code == 409 and json.loads(got.body)["error"] == "neo_itself", got.body
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)


def test_when_the_click_itself_moves_the_page_the_answer_says_what_happened(monkeypatch, site):
    """The field was clicked and nothing typed; "nothing was clicked" is untrue."""
    from neo.domain import browser_rule
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setitem(PAGES, "/hop", b'<input id="addr" onclick="history.pushState(0, 0, \'/next\')">')
    monkeypatch.setattr(browser_rule, "site", lambda url: "next" if "/next" in str(url) else "hop")
    monkeypatch.setattr(browser_rule, "may_act", lambda store, who, task, names: (
        browser_rule._asked({"id": "h1"}, "Clicking and typing on next needs a yes.")
        if "next" in names else None))

    class _App:
        class state:  # noqa: N801
            store = type("S", (), {"get_user": lambda self, who: {"role": "super_admin"}})()

    async def go():
        task = 4018
        ws, s = await _open(task, site + "/checkout")
        _, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/hop"})
        r = _Req(REQ, {"action": "type", "selector": "#addr", "text": "x", "tab": out["tab"]})
        r.app = _App()
        r.session["user"]["_turn_token"] = task
        got = await bs.browser_pane_act(r, task)
        said = json.loads(got.body)
        assert got.status_code == 409 and said["error"] == "needs_yes" and said["held"] == "h1", said
        assert "click into the field went through" in said["msg"] and "Nothing was typed." in said["msg"]
        assert "Nothing was clicked" not in said["msg"] and "needs a yes" in said["msg"]
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)


# --- instant open --------------------------------------------------------------------

def test_second_open_paints_the_last_frame_at_once(monkeypatch, site):
    async def body(mac):
        task = 4007
        ws1, s1 = await _open(task, site + "/checkout")
        for _ in range(100):
            if ws1.first_frame:
                break
            await asyncio.sleep(0.05)
        assert ws1.first_frame, "the first open streamed"
        first_open = ws1.first_frame
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        ws2, s2 = await _open(task, site + "/checkout")
        for _ in range(100):
            if ws2.first_frame:
                break
            await asyncio.sleep(0.05)
        assert ws2.first_cached is not None, "the last frame painted before the attach"
        assert ws2.first_cached < (ws2.first_frame or 99)
        print(f"\nPANE_OPEN_TIMING first_open_first_live={first_open*1000:.0f}ms "
              f"second_open_first_paint={ws2.first_cached*1000:.0f}ms "
              f"second_open_first_live={(ws2.first_frame or 0)*1000:.0f}ms")
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s2, 30)
    _run_desktop(monkeypatch, body)


# --- the cross-thread tab index + attach ---------------------------------

def _stub_driver(monkeypatch, calls):
    async def ensure(app, tn, who, platform, timeout=60.0, want_tab=None, **_kw):
        calls.append((tn, who, platform, want_tab))
        return ({"requester": who, "tab": lambda: want_tab}, None)
    monkeypatch.setattr(bs, "_ensure_driver", ensure)


def test_index_lists_only_the_requesters_own_tabs_across_threads():
    tabs.register(10, REQ, "TABAAAA1", runtime="desktop", device_id="mac")
    tabs.register(11, REQ, "TABAAAA2", runtime="vps")
    tabs.register(10, OTHER, "TABBBBB1", runtime="desktop")  # same task number
    tabs.register(12, OTHER, "TABBBBB2")
    mine = tabs.list_requester_tabs(REQ)
    assert sorted(r["id"] for r in mine) == ["TABAAAA1", "TABAAAA2"]
    assert all(r["requester"] == REQ for r in mine)
    assert {r["id"]: r["task"] for r in mine} == {"TABAAAA1": 10, "TABAAAA2": 11}
    assert [r["id"] for r in tabs.list_requester_tabs(OTHER)] in (
        ["TABBBBB1", "TABBBBB2"], ["TABBBBB2", "TABBBBB1"])
    assert tabs.list_requester_tabs("") == []
    r = bs.browser_tabs_index(_Req(REQ))  # plain def: runs in the thread pool
    body = json.loads(r.body)
    assert r.status_code == 200 and body["ok"] is True
    assert sorted(t["id"] for t in body["tabs"]) == ["TABAAAA1", "TABAAAA2"]


def test_index_is_newest_touched_first(monkeypatch):
    clock = {"t": 100.0}
    monkeypatch.setattr(tabs, "_now", lambda: clock["t"])
    tabs.register(10, REQ, "TABOLD001")
    clock["t"] = 200.0
    tabs.register(11, REQ, "TABNEW001")
    assert [r["id"] for r in tabs.list_requester_tabs(REQ)] == ["TABNEW001", "TABOLD001"]


def test_index_route_needs_a_session():
    class _Anon(_Req):
        def __init__(self):
            super().__init__(None)
            self.session = {}
    r = bs.browser_tabs_index(_Anon())  # plain def: runs in the thread pool
    assert r.status_code == 401 and json.loads(r.body)["error"] == "not_signed_in"


def test_attach_refuses_another_requesters_tab_even_with_its_id(monkeypatch):
    calls: list = []
    _stub_driver(monkeypatch, calls)
    tabs.register(20, OTHER, "TABBBBB9", runtime="desktop", device_id="their-mac")
    assert tabs.find_any(REQ, "TABBBBB9") is None
    # Even from the SAME task number the other requester's tab lives under.
    for task in (20, 21):
        code, out = asyncio.run(_act(task, REQ, {"action": "attach", "tab_id": "TABBBBB9"}))
        assert code == 404 and out["error"] == "tab_unknown"
        assert tabs.listing(task, REQ) == []
    assert calls == []  # never reached the driver
    assert tabs.owner(20, "TABBBBB9") == OTHER


def test_attach_binds_a_tab_from_another_thread_of_the_same_requester(monkeypatch):
    calls: list = []
    _stub_driver(monkeypatch, calls)
    broadcast: list = []

    async def bc(tn, who):
        broadcast.append((tn, who))
    monkeypatch.setattr(bs, "_broadcast_tabs", bc)
    monkeypatch.setattr(bs, "_arm_dead_hand", lambda: None)
    tabs.register(30, REQ, "TABAAAA7", runtime="desktop", device_id="mac-air",
                  url="https://example.com/a", title="A")
    assert tabs.find_any(REQ, "TABAAAA7")[0] == 30
    code, out = asyncio.run(_act(31, REQ, {"action": "attach", "tab_id": "TABAAAA7"}))
    assert code == 200, out
    assert out == {"ok": True, "attached": "TABAAAA7", "from_task": 30}
    got = tabs.listing(31, REQ)
    assert [t["id"] for t in got] == ["TABAAAA7"]
    assert got[0]["active"] and got[0]["origin"] == "attach"
    assert got[0]["device_id"] == "mac-air" and got[0]["runtime"] == "desktop"
    assert calls == [(31, REQ, None, "TABAAAA7")]
    assert broadcast == [(31, REQ)]
    assert tabs.listing(31, OTHER) == []


def test_attach_without_a_driver_answers_like_any_step(monkeypatch):
    async def ensure(app, tn, who, platform, timeout=60.0, want_tab=None, **_kw):
        return None, "bridge refused"
    monkeypatch.setattr(bs, "_ensure_driver", ensure)
    tabs.register(40, REQ, "TABAAAA8", runtime="desktop", device_id="mac")
    code, out = asyncio.run(_act(41, REQ, {"action": "attach", "tab_id": "TABAAAA8"}))
    assert code == 503 and out["error"] == "bridge refused"
    code, out = asyncio.run(_act(41, REQ, {"action": "attach"}))
    assert code == 400 and out["error"] == "tab_required"


@pytest.mark.parametrize("step", [
    {"action": "click", "nx": .5, "ny": .5}, {"action": "key", "key": "Enter"},
    {"action": "type", "text": "x"}])
def test_a_press_never_lands_on_a_page_that_came_up_after_the_answer(monkeypatch, site, step):
    """A click at a place, a key and typing go to whatever page is there: it must
    still be the page the answer was about."""
    from neo.domain import browser_rule
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setitem(PAGES, "/moved", (
        b'<body style="margin:0"><input autofocus style="width:100vw;height:100vh">'
        b'<script>for (const k of ["mousedown", "keydown", "input"])'
        b' addEventListener(k, () => { document.title = "PRESSED" }, true)</script>'))
    real_urls, pages = browser_rule.page_urls, []

    async def urls_then_move(page, cdp=None):
        got = await real_urls(page, cdp)
        if not pages:
            pages.append(page)
            await page.evaluate("u => { setTimeout(() => { location = u }, 0) }", site + "/moved")
            await asyncio.sleep(1.5)
        return got
    monkeypatch.setattr(browser_rule, "page_urls", urls_then_move)
    monkeypatch.setattr(browser_rule, "site", lambda url: "mail" if "/moved" in str(url) else "")
    monkeypatch.setattr(browser_rule, "may_act", lambda store, who, task, names: (
        browser_rule._asked({"id": "h1"}, "Clicking and typing on mail needs a yes.")
        if "mail" in names else None))

    class _App:
        class state:  # noqa: N801
            store = type("S", (), {"get_user": lambda self, who: {"role": "super_admin"}})()

    async def go():
        task = 4019
        ws, s = await _open(task, site + "/checkout")
        _, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/checkout"})
        r = _Req(REQ, {**step, "tab": out["tab"]})
        r.app = _App()
        r.session["user"]["_turn_token"] = task
        got = await bs.browser_pane_act(r, task)
        assert got.status_code in (200, 409), got.body
        await pages[0].wait_for_url("**/moved", timeout=8000)     # it goes on afterwards
        await asyncio.sleep(.5)
        assert await pages[0].title() != "PRESSED"
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run_server(go)
