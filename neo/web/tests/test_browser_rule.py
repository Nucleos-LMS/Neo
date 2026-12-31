"""A turn clicks and types on a mail, chat or social site only with the person's
yes for that site and task; an app script only with a yes for its exact text."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

pytest.importorskip("authlib")

from starlette.websockets import WebSocketDisconnect  # noqa: E402

from neo.core import service_send as S  # noqa: E402
from neo.domain import app_automations, browser_broker as bb  # noqa: E402
from neo.domain import browser_rule as B, org_apps  # noqa: E402
from neo.web.tests.test_turn_routes import ALEX, HARP, box, turn  # noqa: E402,F401


def yes(store, who, held_id, say=True):
    q = S.question(store, held_id, who)
    return S.decide(store, held_id, q["digest"], by=who, yes=say, via="test")


@pytest.mark.parametrize("url,name", [
    ("https://app.slack.com/client/T1", "slack.com"),
    ("https://MAIL.google.com./mail/u/0", "mail.google.com"),
    ("https://user@x.com:443/compose", "x.com"),
    ("blob:https://web.whatsapp.com/1", "whatsapp.com"),
    ("https://webmail.example.org/", "webmail.example.org"),
    ("https://acme.sharepoint.com/a", "sharepoint.com"),
    ("https://notx.com/", None), ("https://x.com.example.net/", None),
    ("https://accounts.google.com/signin", None), ("https://news.example.org/", None),
    ("about:blank", None), ("", None), ("https://[bad", None)])
def test_which_sites_need_a_yes(url, name):
    assert B.site(url) == name


def test_an_install_adds_its_own_sites(monkeypatch):
    assert B.site("https://portal.example.org/") is None
    monkeypatch.setenv("NEO_SEND_SITES", "portal.example.org, other.test")
    assert B.site("https://a.portal.example.org/") == "portal.example.org"


def test_a_yes_is_for_one_site_one_task_and_a_short_time(box, monkeypatch):
    s, a, b = box.base, box.t["ha"], box.t["hb"]
    assert B.may_act(s, HARP, a, []) is None
    no = B.may_act(s, HARP, a, ["slack.com"])
    assert no["error"] == "needs_yes" and "digest" not in json.dumps(no)
    yes(s, HARP, no["held"])
    assert B.may_act(s, HARP, a, ["slack.com"]) is None
    assert B.may_act(s, HARP, a, ["slack.com", "x.com"])["error"] == "needs_yes"
    assert B.may_act(s, HARP, b, ["slack.com"])["error"] == "needs_yes"
    assert B.may_act(s, ALEX, box.t["aa"], ["slack.com"])["error"] == "needs_yes"
    now = time.time()
    monkeypatch.setattr(B.time, "time", lambda: now + B.MINUTES * 60 + 60)
    assert B.may_act(s, HARP, a, ["slack.com"])["error"] == "needs_yes"


def test_a_no_and_a_fault_are_both_no(box, monkeypatch):
    s, a = box.base, box.t["ha"]
    yes(s, HARP, B.may_act(s, HARP, a, ["slack.com"])["held"], say=False)
    assert B.may_act(s, HARP, a, ["slack.com"])
    monkeypatch.setattr(B, "_said_yes", lambda *a, **k: 1 / 0)
    assert B.may_act(s, HARP, a, ["slack.com"])["ok"] is False


@pytest.fixture
def app(box, monkeypatch):
    rec = {"spec": {}, "source": "print('one')", "owner": HARP}
    monkeypatch.setattr(org_apps, "get_spec", lambda slug: rec["spec"])
    monkeypatch.setattr(app_automations, "get_automation", lambda slug: {"source": rec["source"]})
    monkeypatch.setattr(org_apps, "_owner_of", lambda slug: rec["owner"])
    monkeypatch.setattr(org_apps, "_visibility_of", lambda slug: "private")
    monkeypatch.setattr(org_apps, "list_shares", lambda slug: [])
    monkeypatch.setattr(org_apps, "list_owners", lambda slug: [])

    def run(who=HARP, **k):
        return B.app_may_run(box.base, who, box.t[who[0] + "a"], "photos", rec["spec"],
                             {"source": rec["source"]}, **k)
    run.rec = rec
    run.ok = lambda who=HARP: yes(box.base, who, S.questions(box.base, who)[0]["id"])
    return run


def test_an_app_yes_ends_when_the_script_changes(app, box):
    assert "needs their yes" in app()
    shown = json.dumps(S.questions(box.base, HARP)[0]["show"])
    assert "print('one')" in shown
    app.ok()
    assert app() is None and app(params={"a": 1}) is None
    app.rec["source"] = "print('two')"
    assert app()


def test_on_a_send_site_the_yes_covers_what_the_app_is_given(app, box, tmp_path):
    app.rec["source"] = "open('https://slack.com/')"
    f = tmp_path / "note.txt"
    f.write_text("hello")
    assert app(params={"text": "hi"}, files=[str(f)])
    app.ok()
    assert app(params={"text": "hi"}, files=[str(f)]) is None
    assert app(params={"text": "other"}, files=[str(f)])
    f.write_text("changed")
    assert app(params={"text": "hi"}, files=[str(f)])


@pytest.mark.parametrize("address", ["https://graph.microsoft.com/v1.0/me/sendMail",
                                     "https://gmail.googleapis.com/gmail/v1/", "https://hooks.zapier.com/x",
                                     "https://docs.googleapis.com/v1/documents", "https://x.app.n8n.cloud/webhook/a"])
def test_an_address_that_sends_mail_for_a_program_is_a_send_site_too(app, box, address):
    app.rec["source"] = f"post({address!r}, params)"
    assert app(params={"text": "hi"})
    app.ok()
    assert app(params={"text": "hi"}) is None and app(params={"text": "other"})


def test_the_question_says_the_yes_covers_what_a_task_hands_over(app, box):
    app()
    assert "whatever a task gives the script" in json.dumps(S.questions(box.base, HARP)[0]["show"])


def test_another_persons_private_app_is_not_shown(app, box):
    app.rec["owner"] = ALEX
    assert app()
    assert not S.questions(box.base, HARP)


def policy(on, neo_hosts=frozenset()):
    p = bb.CdpPolicy("lease", on_send_site=on, neo_hosts=neo_hosts)
    p.observe({"method": "Target.attachedToTarget", "params": {
        "sessionId": "s1", "targetInfo": {"targetId": "T1", "type": "page", "url": ""}}})
    p.owned.add("T1")
    settle(p)
    return p


def settle(p):
    """The browser answers the policy's own commands (its watch on each tab)."""
    while out := p.outbox():
        for m in out:
            res = {}
            if m["method"] == "Target.attachToTarget":
                tid = m["params"]["targetId"]
                res = {"sessionId": "g-" + tid}
                p.observe({"method": "Target.attachedToTarget", "params": {
                    "sessionId": "g-" + tid, "targetInfo": {"targetId": tid, "type": "page", "url": ""}}})
            elif m["method"] == "Page.getNavigationHistory":
                res = {"currentIndex": 0, "entries": [{"url": ""}]}
            p.observe({"id": m["id"], "result": res})


def cmd(p, method, params=None, sid="s1"):
    out = p.check({"id": 7, "method": method, "sessionId": sid, "params": params or {}})
    settle(p)
    while out is False and (late := p.released()):      # it waited for the watch
        out = p.check(late[0])
        settle(p)
    assert out is not False, "still waiting"
    return out if isinstance(out, str) else None        # a dict goes on, made safe


def at(p, url, sid="s1"):
    p.observe({"method": "Page.frameNavigated", "sessionId": sid, "params": {"frame": {"url": url}}})
    settle(p)


def test_a_script_gets_no_cookies_and_runs_no_address():
    from neo.domain.browser_broker import NEVER_METHODS
    assert {"Network.getCookies", "Network.getAllCookies", "Storage.getCookies"} <= NEVER_METHODS


def test_the_relay_asks_when_a_script_lands_on_a_send_site():
    asked = []
    p = policy(lambda s: asked.append(s) or "needs a yes")
    assert not cmd(p, "Page.enable")
    at(p, "https://news.example.org/")

    def judge(method, params):
        return cmd(p, method, params)
    assert not judge("Input.insertText", {"text": "x"})
    at(p, "https://app.slack.com/")
    assert judge("Input.insertText", {"text": "x"}) == "needs a yes"
    assert judge("Runtime.evaluate", {"expression": "1"}) == "needs a yes"
    assert not judge("Page.captureScreenshot", {})
    assert asked == ["slack.com"]
    assert "script" in judge("Page.navigate", {"url": " JavaScript:alert(1)"})


def test_a_tab_whose_address_neo_does_not_know_needs_a_yes():
    p = policy(lambda s: f"yes for {s}?")
    click = lambda: cmd(p, "Input.dispatchMouseEvent")  # noqa: E731
    assert "does not know" in click()
    at(p, "https://news.example.org/")            # said while nobody listens for later moves
    assert "does not know" in click()
    assert cmd(p, "Page.enable", {"x": 1}) and "does not know" in click()
    assert not cmd(p, "Page.enable")
    assert "does not know" in click()
    p.observe({"id": 7, "sessionId": "s1", "result": {
        "frameTree": {"frame": {"id": "T1", "url": "https://news.example.org/"}}}})
    assert not click()
    assert not cmd(p, "Page.navigate", {"url": "https://x.com/"})
    assert click() == "yes for x.com?"            # sent there, not landed yet
    at(p, "https://news.example.org/2")
    assert not click()
    p.observe({"method": "Target.detachedFromTarget", "params": {"sessionId": "s1"}})
    assert click()


def test_a_script_cannot_store_or_wrap_what_neo_would_refuse():
    from neo.domain.browser_stealth import BRIDGE_INIT_JS
    p = policy(lambda s: "needs a yes")
    cmd(p, "Page.enable")
    at(p, "https://news.example.org/")
    init = "Page.addScriptToEvaluateOnNewDocument"
    assert cmd(p, init, {"source": "fetch('/send')"}) == "needs a yes"
    assert cmd(p, init, {"source": "(() => {})();fetch('/send');(() => {})();"}) == "needs a yes"
    assert not cmd(p, init, {"source": "", "worldName": "u"})
    assert not cmd(p, init, {"source": f"(() => {{\n      {BRIDGE_INIT_JS}\n    }})();"})
    for m in ("Target.sendMessageToTarget", "Target.exposeDevToolsProtocol", "Debugger.evaluateOnCallFrame",
              "Tracing.start", "Network.getCookies", "Page.enable2"):
        assert cmd(p, m, {"targetId": "T1"}), m
    assert cmd(p, "Runtime.evaluate", sid="unknown")
    # an answer made up for a send site is that site's own script
    for url, asks in (("https://app.slack.com/a.js", True), ("https://news.example.org/a.js", False)):
        p.observe({"method": "Fetch.requestPaused", "sessionId": "s1",
                   "params": {"requestId": "r1", "request": {"url": url}}})
        assert bool(cmd(p, "Fetch.fulfillRequest", {"requestId": "r1", "responseCode": 200})) is asks
    assert cmd(p, "Fetch.fulfillRequest", {"requestId": "r1", "responseCode": 200})
    p.sessions["s2"] = "T2"
    for m in ("Network.getResponseBody", "Fetch.enable", "Page.startScreencast"):
        assert "not this thread's" in cmd(p, m, sid="s2")


@pytest.fixture
def pipe():
    """``cdp_filter.pump`` between a script and a browser made of two socket pairs."""
    import socket
    import threading
    from neo.domain import cdp_filter as F
    script, a = socket.socketpair()
    browser, b = socket.socketpair()
    seen = []

    def run():
        F.pump(a, b, lambda m: seen.append(m) or ("no" if m.get("method") == "Bad" else None),
               lambda m: None, bb.refusal_frame)
        a.close(), b.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    browser.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
    script.settimeout(5), browser.settimeout(5)
    assert script.recv(100).startswith(b"HTTP/1.1 101")

    def read(sock):
        r = F._Reader(sock)
        while r.fill():
            for _fin, op, data, _raw in r.frames():
                return op, data
        return None
    yield type("P", (), {"script": script, "browser": browser, "seen": seen, "read": staticmethod(read), "F": F})
    script.close(), browser.close()
    t.join(5)


def test_every_command_is_read_whatever_kind_of_message_carries_it(pipe):
    F = pipe.F
    pipe.script.sendall(F.encode(b'{"id":1,"method":"Bad"}', masked=True))
    assert b"refused" in pipe.read(pipe.script)[1]
    # one reading only: a name given twice reaches the browser once
    pipe.script.sendall(F.encode(b'{"id":2,"method":"Bad","method":"Good"}', masked=True))
    op, data = pipe.read(pipe.browser)
    assert op == 1 and data == b'{"id": 2, "method": "Good"}'
    pipe.script.sendall(F.encode(b'[{"id":3,"method":"Bad"}]', masked=True))
    assert pipe.read(pipe.browser) is None


def test_a_command_in_a_binary_message_goes_nowhere(pipe):
    pipe.script.sendall(pipe.F.encode(b'{"id":1,"method":"Bad"}', 0x2, masked=True))
    assert pipe.read(pipe.script) == (0x8, b"\x03\xeb")       # 1003: the connection ends
    assert pipe.read(pipe.browser) is None and pipe.seen == []


def test_a_script_sees_no_cookie_in_network_events(pipe):
    ev = {"method": "Network.requestWillBeSentExtraInfo", "params": {
        "requestId": "1", "headers": {"Cookie": "SECRET1", "authorization": "SECRET2", "accept": "x"},
        "associatedCookies": [{"cookie": {"value": "SECRET3"}}],
        "responseHeaders": [{"name": "Set-Cookie", "value": "SECRET4"}, {"name": "a", "value": "b"}],
        "requestHeadersText": "Cookie: SECRET5"}}
    pipe.browser.sendall(pipe.F.encode(json.dumps(ev).encode()))
    got = pipe.read(pipe.script)[1].decode()
    assert "SECRET" not in got
    p = json.loads(got)["params"]
    assert p["requestId"] == "1" and p["headers"]["accept"] == "x"
    assert p["responseHeaders"] == [{"name": "a", "value": "b"}]


def test_the_viewer_stream_is_not_for_a_turn(box):
    from neo.web.routes import browser_session as bs
    name = bs.WEB_PLATFORM
    with box.websocket_connect(f"/ws/browser-session/{name}?task={box.t['ha']}&url=https://example.org/",
                               headers={**turn(box), "host": "127.0.0.1:8443"}) as ws:
        assert "can't open this" in ws.receive_text()
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
    assert e.value.code == 4403


@pytest.mark.parametrize("path,body", [
    ("act", {"action": "click", "x": 1, "y": 1}), ("act", {"action": "type", "text": "x"}),
    ("act", {"action": "paste"}), ("vault", {"entry_id": "1"}), ("pilot", {"goal": "send"})])
def test_home_vm_steps_of_a_turn_wait_for_a_yes(box, monkeypatch, path, body):
    from neo.web.routes import vm
    monkeypatch.setattr(vm, "_gate", lambda request, task: (HARP, None))
    route = next(r.path for r in vm.router.routes if r.path.endswith("/" + path))
    r = box.post(route.replace("{task}", str(box.t["ha"])), headers=turn(box), json=body)
    assert r.status_code == 409 and r.json()["error"] == "needs_yes", (r.status_code, r.text)


def test_a_turns_vm_run_stops_when_its_yes_ends(box, monkeypatch):
    """The run is asked for once and lasts longer than the yes."""
    import threading
    from types import SimpleNamespace as N
    from neo.domain import home_vm, vm_windows
    from neo.web.routes import browser_session, vm
    s, n, out, done = box.base, box.t["ha"], [], threading.Event()
    yes(s, HARP, B.may_act(s, HARP, n, [B.HOME_VM])["held"])
    session = N(vm=N(label="Air"), device="d", lease=lambda *a: None, unlease=lambda: None,
                state=lambda: {}, switch=lambda t: None)
    monkeypatch.setattr(vm, "_gate", lambda request, task: (HARP, None))
    monkeypatch.setattr(vm, "_session", lambda *a: session)
    monkeypatch.setattr(vm_windows, "forget_focus", lambda d: None)
    monkeypatch.setattr(browser_session, "_wake_thread", lambda *a: done.set())
    now = time.time()

    def pilot(v, goal, *, interrupt=None, **k):
        ask = interrupt or (lambda: None)
        out.append(ask())
        monkeypatch.setattr(B.time, "time", lambda: now + B.MINUTES * 60 + 60)
        out.append(ask())
        return {"ok": False, "steps": 1, "text": ""}
    monkeypatch.setattr(home_vm, "pilot", pilot)
    route = next(r.path for r in vm.router.routes if r.path.endswith("/pilot"))
    r = box.post(route.replace("{task}", str(n)), headers=turn(box), json={"goal": "look"})
    assert r.status_code == 202 and done.wait(10), r.text
    assert out[0] is None and "has ended" in str(out[1])


def test_a_person_is_never_asked_for_their_own_click(box, monkeypatch):
    from neo.web.routes import vm
    from types import SimpleNamespace as N
    monkeypatch.setattr("neo.web.browser_broker_glue.from_turn", lambda r: False)
    assert asyncio.run(vm._turn_needs_yes(N(), HARP, 1)) is None


@pytest.mark.parametrize("url,own", [
    ("https://neo.example.com/app/tasks/7", True), ("https://NEO.example.com./approve/x", True),
    ("blob:https://neo.example.com/1", True), ("https://board.apps.example.com/t/x/", True),
    ("http://127.0.0.1:8443/app", True), ("http://localhost:8443/", True),
    ("http://[::1]:8443/", True), ("view-source:http://localhost:8443/", True),
    ("http://localhost:3000/", False), ("https://neo.example.com.evil.test/", False),
    ("https://example.com/", False)])
def test_neos_own_pages_are_never_a_turns_to_click(box, monkeypatch, url, own):
    """The page where the person says yes is open in their signed-in browser."""
    monkeypatch.setenv("NEO_PUBLIC_HOST", "neo.example.com")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://neo.example.com")
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.apps.example.com")
    assert (B.site(url) == B.SELF) is own
    no = B.may_act(box.base, HARP, box.t["ha"], B.sites([url]))
    assert (no["error"] if own else no) == ("neo_itself" if own else None)
    p = policy(lambda s: "asked", neo_hosts=None)              # as installed
    assert not cmd(p, "Page.enable")
    at(p, url)
    # A script is kept off every address of the computer itself, and may not even
    # look at Neo. An app's own page it may look at: no Neo session is there.
    away = own or "//localhost" in url
    assert bool(cmd(p, "Input.insertText", {"text": "x"})) is away
    assert bool(cmd(p, "Page.captureScreenshot")) is (away and ".apps." not in url)


def test_the_question_for_the_home_vm_says_it_cannot_see_neos_own_page(box):
    me = S.Caller(store=box.base, requester=HARP, task_number=box.t["ha"])
    for name, said in ((B.HOME_VM, True), ("slack.com", False)):
        view = S.hold(me, B.CONTROL, {"site": name})
        q = str(S.question(box.base, view["id"], HARP)["show"])
        assert ("signed in to Neo itself" in q) is said


@pytest.mark.parametrize("perms,said", [(["home_vm"], True), (["device_browser"], False), (None, False)])
def test_the_question_for_an_app_in_the_home_vm_says_so_too(app, box, perms, said):
    app.rec["spec"] = {"permissions": perms} if perms else {}
    assert app(exact=said)
    q = json.dumps(S.questions(box.base, HARP)[0]["show"])
    assert ("signed out of Neo there" in q) is ("signed in to Neo itself" in q) is said
    assert ("home VM" in q) is said


def test_no_yes_can_be_asked_for_neos_own_page(box, monkeypatch):
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://neo.example.com")
    me = S.Caller(store=box.base, requester=HARP, task_number=box.t["ha"])
    with pytest.raises(S.Refused) as e:
        S.hold(me, B.CONTROL, {"site": "neo.example.com"})
    assert e.value.code == "neo_itself"
