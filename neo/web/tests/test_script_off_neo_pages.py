"""An app's browser script may not open, read or act on Neo's own pages.

The policy is fed the CDP messages Chrome sends; the pump test runs it over
real sockets. No browser here: how a real Chrome orders these events, and that
Playwright still connects with a Neo tab open, needs one."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from neo.domain import browser_broker as bb, cdp_filter

ANN, BOB = "ann@corp-a.example", "bob@corp-a.example"
NEO = "https://neo.corp-a.example/app/tasks/7"
OUT = "https://shop.example.net/"
# soft hyphen, zero-width space/joiners, word joiner, BOM, variation selectors, ...
UNSEEN = "\u00ad\u034f\u200b\u200c\u200d\u2060\u2063\ufe00\ufe0f\ufeff\u180b\u115f\u3164\uffa0\u202e\U000e0100\U000e0041"
OWNERS = {"mac-1": ANN, "mac-2": BOB}


@pytest.fixture(autouse=True)
def hosts(monkeypatch, tmp_path):
    from neo.core import org_config, public_urls
    monkeypatch.setattr(org_config, "readable", lambda db=None: True)
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(public_urls, "host", lambda: "neo.corp-a.example")
    monkeypatch.setattr(public_urls, "legacy_hosts", lambda: ["old.corp-a.example"])
    monkeypatch.setattr(public_urls, "feed_host", lambda: "")
    monkeypatch.setenv("NEO_ALLOWED_ORIGINS", "https://dev.corp-a.example:8443")


class Chrome:
    """The browser's side of one policy: sends events, answers our commands
    in the order a browser does, and keeps them in ``ours``."""

    def __init__(self, task=7, lease=None):
        self.lease = lease or bb.acquire(task=task, requester=ANN, surface="device",
                                         slug="shop", device_id="mac-1")
        self.p = bb.CdpPolicy(self.lease["id"], "mac-1")
        self.n, self.ours = 0, []
        self.history: dict[str, list[str]] = {}         # tab -> addresses, last is shown
        self.fails: set[str] = set()                    # our commands that get an error
        self.silent: set[str] = set()                   # ... and no answer
        self.settle()

    def settle(self):
        while out := self.p.outbox():
            for m in out:
                self.ours.append(m)
                self._answer(m)

    def _answer(self, m):
        method, res = m["method"], {}
        if method in self.silent:
            return
        if method in self.fails:
            self.p.observe({"id": m["id"], "error": {"code": -32000, "message": "busy"}})
            return
        if method == "Target.attachToTarget":
            tid = m["params"]["targetId"]
            res = {"sessionId": "g-" + tid}
            assert self.p.observe({"method": "Target.attachedToTarget", "params": {
                "sessionId": "g-" + tid,
                "targetInfo": {"targetId": tid, "type": "page", "url": OUT}}}) is False
        elif method == "Target.detachFromTarget":
            self.p.observe({"method": "Target.detachedFromTarget", "params": m["params"]})
        elif method == "Page.getNavigationHistory":
            at = self.history.get(m["sessionId"][2:], [OUT])
            res = {"currentIndex": len(at) - 1, "entries": [{"url": u} for u in at]}
        assert self.p.observe({"id": m["id"], "result": res}) is False

    def ask(self, method, sid=None, **params):
        self.n += 1
        self.settle()
        out = self.p.check({"id": self.n, "method": method, "params": params,
                            **({"sessionId": sid} if sid else {})})
        self.settle()
        while out is False and (late := self.p.released()):
            out = self.p.check(late[0])
            self.settle()
        return out

    def refused(self, *a, **k) -> bool:
        return isinstance(self.ask(*a, **k), str)

    def say(self, method, sid=None, **params):
        out = self.p.observe({"method": method, "params": params,
                              **({"sessionId": sid} if sid else {})})
        self.settle()
        return out

    def attach(self, tid, url="", sid=None, kind="page", as_=None, **info):
        as_ = as_ or "s-" + tid
        self.told = self.say("Target.attachedToTarget", sid=sid, sessionId=as_,
                             targetInfo={"targetId": tid, "type": kind, "url": url, **info})
        return as_

    def tab(self, tid="T1", url=OUT):
        """A tab the script opens itself."""
        assert self.ask("Target.createTarget", url="about:blank") is None
        self.p.observe({"id": self.n, "result": {"targetId": tid}})
        self.settle()
        sid = self.attach(tid, "about:blank")
        self.go(sid, tid, url)
        return sid

    def go(self, sid, frame, url, **more):
        self.say("Page.frameNavigated", sid=sid, frame={"id": frame, "url": url, **more})

    def wants(self, tid, url, rid="r1", frame=None, method="GET"):
        """The tab asks for a document: what our session answers."""
        self.ours.clear()
        assert self.say("Fetch.requestPaused", sid="g-" + tid, requestId=rid,
                        frameId=frame or tid, request={"url": url, "method": method}) is False
        return [m["method"] for m in self.ours]

    def cut(self, *sids) -> bool:
        """Were these sessions of the script ended (and no tab closed)?"""
        assert "Target.closeTarget" not in [m["method"] for m in self.ours]
        ended = [m["params"]["sessionId"] for m in self.ours
                 if m["method"] == "Target.detachFromTarget"]
        return set(sids) <= set(ended)


@pytest.mark.parametrize("url", [
    NEO, "HTTPS://NEO.Corp-A.example./x", "https://neo.corp-a.example:443/", "wss://neo.corp-a.example/",
    "https://shop.example.net@neo.corp-a.example/", "https://old.corp-a.example/",
    "https://dev.corp-a.example:8443/", "view-source:" + NEO, "blob:" + NEO,
    "https:\\\\neo.corp-a.example\\x", "https:neo.corp-a.example", "ht\ntps://neo.corp-a.example/",
    "https://%6eeo.corp-a.example/", "https://neo\u3002corp-a.example/", "http://localhost:8443/",
    "http://127.0.0.1/", "http://127.1/", "http://2130706433/", "http://0x7f.0.0.1/",
    "http://[::1]:8443/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "https://", "https://:80/",
    # what a browser drops from a hostname, or shows as nothing
    *(f"https://ne{c}o.corp-a.example/" for c in UNSEEN),
    *(f"https://{c}neo.corp-a.example{c}/" for c in UNSEEN),
    *(f"http://local{c}host:8443/" for c in UNSEEN), *(f"http://127.0{c}.0.1/" for c in UNSEEN),
    "https://ne%C2%ADo.corp-a.example/", "https://ne%E2%80%8Bo.corp-a.example/",
    "https://\uff4eeo\uff0ecorp-a\uff61example/",
    # a name no browser and no resolver has to agree on: refused, Neo or not
    *(f"https://shop{c}.example.net/" for c in UNSEEN),
    "https://shop.example.net\uff0fx/", "https://shop\uff20neo.example.net/", "https://a%2Fb.example/",
    "https://a%252eb.example/", "https://shop%3A.example.net/", "https://shop%20.example.net/",
    "https://shop%00.example.net/", "https://shop%FF.example.net/", "http://[shop.example.net]/",
    "http://[fe80::1%25eth0]/", "http://[::1/"])
def test_a_script_cannot_open_neo_by_any_name(url):
    c = Chrome()
    sid = c.tab()
    assert c.refused("Page.navigate", sid, url=url)
    assert c.refused("Target.createTarget", url=url)


@pytest.mark.parametrize("url", [
    OUT, "about:blank", "data:text/html,hi", "https://neo.corp-a.example.evil.example/",
    "https://corp-a.example/", "https://shop.apps.neo.corp-a.example/",
    "https://shop.example.net/?next=" + NEO, "http://10.0.0.7/", "http://[2001:db8::7]:8080/x",
    "https://m\u00fcnchen.example/", "https://xn--mnchen-3ya.example/", "https://\u4f8b\u3048.example/",
    "https://my_shop.example.net./", "https://shop.example.net/a\u00adb?q=\u200b#\ufe0f",
    "https://us\u200ber@shop.example.net/"])
def test_every_other_address_still_opens(url):
    c = Chrome()
    sid = c.tab()
    assert c.ask("Page.navigate", sid, url=url) is None
    out = c.ask("Target.createTarget", url=url)         # opened empty, then sent there
    if url == "about:blank":
        assert out is None
        return
    assert out["params"] == {"url": "about:blank"}
    c.ours.clear()
    assert c.p.observe({"id": out["id"], "result": {"targetId": "T2"}}) is None
    c.settle()
    did = [m["method"] for m in c.ours]
    assert did.index("Fetch.enable") < did.index("Page.navigate")
    assert [m["params"] for m in c.ours if m["method"] == "Page.navigate"] == [{"url": url}]


def test_a_relay_without_a_policy_passes_nothing_and_leaves_no_socket_open():
    import socket
    from neo.domain import app_egress_proxy as pxy
    chrome = socket.create_server(("127.0.0.1", 0))
    chrome.settimeout(5)

    def cannot():
        raise RuntimeError("settings unreadable")
    ws = f"ws://127.0.0.1:{chrome.getsockname()[1]}/devtools"
    try:
        with pxy.BridgeRelay(ws, policy_factory=cannot) as relay:
            port = int(relay.url.rsplit(":", 1)[1].split("/")[0])
            with socket.create_connection(("127.0.0.1", port), timeout=5) as script:
                script.sendall(b"GET /devtools HTTP/1.1\r\nHost: x\r\n\r\n")
                up, _ = chrome.accept()
                with up:
                    up.settimeout(5)
                    while up.recv(4096):            # the handshake, then the end
                        pass
                try:
                    assert script.recv(4096) == b""
                except ConnectionResetError:
                    pass
            assert relay.policies == []
    finally:
        chrome.close()


def test_neo_on_an_international_name_is_known_in_both_spellings():
    from neo.core import public_urls as pu
    for mine in ("neo.m\u00fcnchen.example", "neo.xn--mnchen-3ya.example"):
        for url in ("https://neo.m\u00fcnchen.example/", "https://NEO.M\u00dcNCHEN.example./",
                    "https://neo.xn--mnchen-3ya.example/", "https://neo.mu\u0308nchen.example/"):
            assert pu.neo_address(url, {mine}) == "neo", (mine, url)


def test_neos_second_address_is_neo_too(monkeypatch):
    """A renamed Neo answers on both names for a while (org_config.public_origins)."""
    from neo.core import org_config
    monkeypatch.setattr(org_config, "public_base_url", lambda **k: NEO)
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", "https://second.corp-b.example:8443")
    c = Chrome()
    sid = c.tab()
    for url in ("https://second.corp-b.example:8443/", "https://SECOND.corp-b.example./x"):
        assert c.refused("Page.navigate", sid, url=url)
        assert c.refused("Target.createTarget", url=url)
        assert bb.shows_neo(url)


@pytest.mark.parametrize("typed", [
    "second.corp-b.example", "https://second.corp-b.example/app", "HTTPS://SECOND.corp-b.example.",
    "https://a b,second.corp-b.example:8443", "https://second.corp-b.example;https://c.example"])
def test_a_second_address_typed_loosely_is_still_neo(monkeypatch, typed):
    """The settings page checks the form; the environment variable is free text."""
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", typed)
    c = Chrome()
    sid = c.tab()
    assert c.refused("Page.navigate", sid, url="https://second.corp-b.example/")
    assert c.ask("Page.navigate", sid, url=OUT) is None


@pytest.mark.parametrize("typed", ["", ",", " , ;"])
def test_no_second_address_refuses_nothing_more(monkeypatch, typed):
    from neo.core import public_urls
    monkeypatch.delenv("VULCAN_PUBLIC_URL_ALIASES", raising=False)
    before = public_urls.neo_hosts()
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", typed)
    assert public_urls.neo_hosts() == before and "" not in before


def test_an_apps_sandbox_cannot_reach_neos_second_address(monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", "https://second.corp-b.example")
    for name in ("neo.corp-a.example", "second.corp-b.example", "Second.corp-b.example."):
        assert org_apps.is_neo_host(name) and org_apps._covers_neo_host(name)
    assert not org_apps.is_neo_host("shop.example.net")
    assert not org_apps._covers_neo_host("shop.example.net")


SECOND = "second.corp-b.example"


@pytest.mark.parametrize("typed", [
    f'"https://{SECOND}"', f"'{SECOND}'", f'["https://{SECOND}"]', f"<https://{SECOND}>",
    f"\ufeffhttps://{SECOND}", f"https:/{SECOND}", f"https//{SECOND}", f"https:{SECOND}",
    f"//{SECOND}/", f"https://{SECOND}|https://c.example", f"https://[bad,{SECOND}"])
def test_a_second_address_in_quotes_or_mistyped_is_still_neo(monkeypatch, typed):
    from neo.core import public_urls
    from neo.domain import org_apps
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", typed)
    assert SECOND in public_urls.neo_hosts()
    assert org_apps.is_neo_host(SECOND)


def test_a_second_address_in_other_letters_is_neo_in_a_browsers_spelling(monkeypatch):
    from neo.core import public_urls
    from neo.domain import org_apps
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", "https://neo.b\u00fccher.example")
    name = "neo.xn--bcher-kva.example"
    hosts = public_urls.neo_hosts()
    assert name in hosts and org_apps.is_neo_host(name) and org_apps._covers_neo_host(name)
    assert name in bb._neo_here(hosts).replace("\\", "")
    assert bb._cookie_for_neo({"domain": ".xn--bcher-kva.example"}, hosts)


@pytest.mark.parametrize("typed", ["https://neo.example, com", "com", "https://neo.example com"])
def test_a_slip_in_the_setting_closes_no_other_site_and_is_told(monkeypatch, caplog, typed):
    from neo.core import public_urls
    from neo.domain import org_apps
    public_urls._told.clear()
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", typed)
    assert not org_apps.is_neo_host("api.shop.com") and not org_apps._covers_neo_host("shop.com")
    assert "'com' is not an address" in caplog.text


def test_a_local_network_name_still_counts_and_a_comma_hides_no_stored_one(monkeypatch):
    from neo.core import public_urls
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", "http://box:8000")
    assert "box" in public_urls.neo_hosts()
    real = public_urls._get
    monkeypatch.setattr(public_urls, "_get", lambda k: f"https://{SECOND}"
                        if k == "public_origin_aliases" else real(k))
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", ",")
    assert SECOND in public_urls.neo_hosts()


@pytest.fixture
def local_site(monkeypatch):
    """What the sandbox's proxy dials, whatever the name: a server here."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    from neo.domain import app_egress_proxy as pxy
    monkeypatch.setattr(pxy.net_reach, "is_inner", lambda ip, *a: False)    # it stands for a public one
    monkeypatch.setattr(pxy.net_reach, "_is_own", lambda sock: False)
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _asks(port: int, name: str) -> int:
    with socket.create_connection(("127.0.0.1", port), 10) as s:
        s.sendall(f"GET http://{name}/ HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
                  .encode("latin-1"))
        return int(s.recv(4096).split()[1])


def test_a_hidden_character_does_not_get_a_sandbox_to_neo(monkeypatch, local_site):
    """The lookup drops a soft hyphen, so the proxy has to as well."""
    from neo.domain import app_egress_proxy as pxy
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", f"https://{SECOND}")
    monkeypatch.setattr(pxy, "resolve_public", lambda h, p: ("127.0.0.1", local_site))
    with pxy.EgressProxy({"corp-a.example", "corp-b.example"}) as p:
        port = int(p.url.rsplit(":", 1)[1])
        for name in (SECOND, "se\u00adcond.corp-b.example", "ne\u00ado.corp-a.example",
                     "\u00adneo.corp-a.example", "x." + SECOND):
            assert _asks(port, name) == 403, name
        assert _asks(port, "shop.corp-b.example") == 200


def test_a_service_apps_own_proxy_keeps_it_off_neo(monkeypatch, tmp_path, local_site):
    """Its unit runs that one file, alone, with the environment written in it."""
    from neo.domain import app_egress_proxy as pxy, app_service
    monkeypatch.setenv("VULCAN_PUBLIC_URL_ALIASES", f"https://{SECOND}")
    monkeypatch.setattr(app_service, "upstream_host", lambda *a: "127.0.0.1")
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    monkeypatch.setattr(app_service, "egress_port", lambda p: port)
    text = app_service.egress_unit_text("shop", {
        "login_url": "https://shop.corp-b.example/", "api_base_url": "https://shop.corp-a.example/"},
        port=port)
    env = dict(line.split("=", 2)[1:] for line in text.splitlines()
               if line.startswith("Environment="))
    alone = tmp_path / "egress_proxy.py"
    shutil.copy(pxy.__file__, alone)
    run = ("import runpy,sys;m=runpy.run_path(sys.argv[1]);"
           f"m['_main'].__globals__['resolve_public']=lambda h,p:('127.0.0.1',{local_site});"
           "m['_main']()")
    p = subprocess.Popen([sys.executable, "-I", "-c", run, str(alone)], env=env, cwd="/",
                         stdout=subprocess.PIPE, text=True)
    try:
        assert "egress proxy on" in p.stdout.readline()
        for name in ("neo.corp-a.example", SECOND, "old.corp-a.example", "se\u00adcond.corp-b.example"):
            assert _asks(port, name) == 403, name
        assert _asks(port, "shop.corp-b.example") == _asks(port, "shop.corp-a.example") == 200
    finally:
        p.terminate()
        p.wait(10)
        p.stdout.close()


@pytest.mark.parametrize("alone", (False, True), ids=("a run", "a service app"))
def test_a_sandbox_cannot_reach_neo_at_a_bare_ip_in_another_spelling(monkeypatch, local_site, alone):
    from neo.domain import app_egress_proxy as pxy, org_apps
    monkeypatch.setattr("neo.core.public_urls.host", lambda: "93.184.216.34")
    never = org_apps._protected_hosts()
    if alone:                                       # its unit holds that one file
        monkeypatch.setitem(sys.modules, "neo.domain.org_apps", None)
    dialled = []
    real = socket.create_connection
    monkeypatch.setattr(pxy.socket, "create_connection", lambda dest, *a, **k: (
        real(dest, *a, **k) if dest[0] == "127.0.0.1"
        else dialled.append(dest[0]) or real(("127.0.0.1", local_site), *a, **k)))
    grants = {"1572395042", "0x5db8d822", "216.34", "215.14"}
    with pxy.EgressProxy(grants, never=never if alone else None) as p:
        port = int(p.url.rsplit(":", 1)[1])
        for name in ("1572395042", "0x5db8d822", "0x5d.0xb8.216.34", "93.184.216.34"):
            assert _asks(port, name) == 403, name
        assert not dialled
        assert _asks(port, "93.184.215.14") == 200 and dialled == ["93.184.215.14"]


@pytest.mark.parametrize("alone", (False, True), ids=("a run", "a service app"))
@pytest.mark.parametrize("setting,dials,other", [
    ("93.184.216.34", "::ffff:93.184.216.34", "::ffff:93.184.215.14"),
    ("1572395042", "93.184.216.34", "93.184.215.14"),
    ("::ffff:93.184.216.34", "93.184.216.34", "93.184.215.14"),
    ("2606:4700:0:0:0:0:0:1111", "2606:4700::1111", "2606:4700::1112")])
def test_neos_ip_is_one_address_however_dns_or_the_setting_spells_it(
        monkeypatch, local_site, alone, setting, dials, other):
    from neo.domain import app_egress_proxy as pxy, org_apps
    monkeypatch.setattr("neo.core.public_urls.host", lambda: setting)
    never = org_apps._protected_hosts()
    if alone:
        monkeypatch.setitem(sys.modules, "neo.domain.org_apps", None)
    dns = {"a.corp-b.example": dials, "b.corp-b.example": other}
    look, real, dialled = socket.getaddrinfo, socket.create_connection, []
    monkeypatch.setattr(pxy.socket, "getaddrinfo", lambda h, *a, **k: (
        [(0, 0, 0, "", (dns[h], 0))] if h in dns else look(h, *a, **k)))
    monkeypatch.setattr(pxy.socket, "create_connection", lambda dest, *a, **k: (
        real(dest, *a, **k) if dest[0] == "127.0.0.1"
        else dialled.append(dest[0]) or real(("127.0.0.1", local_site), *a, **k)))
    with pxy.EgressProxy({"corp-b.example"}, never=never if alone else None) as p:
        port = int(p.url.rsplit(":", 1)[1])
        assert _asks(port, "a.corp-b.example") == 403 and not dialled
        assert _asks(port, "b.corp-b.example") == 200 and len(dialled) == 1


@pytest.mark.parametrize("neo,again", [("93.184.216.34", "1572395042"),
                                       ("2606:4700::1111", "six.corp-b.example")])
def test_neos_ip_is_refused_over_https_and_kept_in_a_service_apps_unit(monkeypatch, local_site, neo, again):
    from neo.domain import app_egress_proxy as pxy, app_service
    monkeypatch.setattr("neo.core.public_urls.host", lambda: neo)
    text = app_service.egress_unit_text("shop", {"login_url": "https://shop.corp-b.example/"}, port=18800)
    never = set(re.search("^Environment=NEO_EGRESS_NEVER=(.*)$", text, re.M)[1].split(","))
    assert neo in never
    dns = {"six.corp-b.example": "2606:4700::1111", "shop.corp-b.example": "93.184.215.14"}
    look, real = socket.getaddrinfo, socket.create_connection
    monkeypatch.setattr(pxy.socket, "getaddrinfo", lambda h, *a, **k: (
        [(0, 0, 0, "", (dns[h], 0))] if h in dns else look(h, *a, **k)))
    monkeypatch.setattr(pxy.socket, "create_connection", lambda dest, *a, **k: real(
        dest if dest[0] == "127.0.0.1" else ("127.0.0.1", local_site), *a, **k))
    for alone in (False, True):
        if alone:
            monkeypatch.setitem(sys.modules, "neo.domain.org_apps", None)
        with pxy.EgressProxy({"corp-b.example", "1572395042"}, never=never if alone else None) as p:
            for name, code in ((again, b"403"), ("shop.corp-b.example", b"200")):
                with real(("127.0.0.1", int(p.url.rsplit(":", 1)[1])), 10) as c:
                    c.sendall(f"CONNECT {name}:443 HTTP/1.1\r\nHost: {name}\r\n\r\n".encode())
                    assert c.recv(200).split()[1] == code, (name, alone)


@pytest.mark.parametrize("tpl,page", [("{slug}-apps.corp-a.example", "other-apps.corp-a.example"),
                                      ("app-{slug}.corp-a.example", "app-other.corp-a.example"),
                                      ("{slug}.apps.corp-a.example", "other.apps.corp-a.example")])
def test_a_sandbox_cannot_reach_another_apps_page_however_it_is_named(monkeypatch, tpl, page):
    from neo.domain import app_egress_proxy as pxy, app_service, org_apps
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", tpl)
    assert org_apps._covers_neo_host(page) and org_apps._covers_neo_host("corp-a.example")
    assert not org_apps._covers_neo_host("shop.corp-a.example")
    assert not pxy.allowed(page, {"corp-a.example"})
    assert pxy.allowed("shop.corp-a.example", {"corp-a.example"})
    text = app_service.egress_unit_text("shop", {"login_url": "https://shop.corp-a.example/"}, port=18800)
    never = re.search("^Environment=NEO_EGRESS_NEVER=(.*)$", text, re.M)[1].split(",")
    monkeypatch.setitem(sys.modules, "neo.domain.org_apps", None)     # as in its own unit
    h = type("H", (pxy._Handler,), {"domains": {"corp-a.example"}, "never": frozenset(never)})
    ask = h.__new__(h)._allowed
    assert not ask(page) and not ask(page.upper()) and ask("shop.corp-a.example")


def test_an_unreadable_address_does_not_prove_a_tab_left_neo():
    c = Chrome()
    c.go(c.tab(), "T1", NEO)
    assert bb.neo_tabs_open()
    t = {"id": bb.neo_tabs_open()[0]["id"], "surface": "device", "script": True,
         "url": "https://sh\u200bop.example.net/"}
    st = {"neo_open": {t["id"]: {}}}
    bb._note_neo(st, t)
    assert st["neo_open"]
    bb._note_neo(st, {**t, "url": OUT})
    assert not st["neo_open"]


def test_ordinary_work_on_an_ordinary_page_is_untouched():
    c = Chrome()
    sid = c.tab()
    for m in ("Runtime.evaluate", "Runtime.callFunctionOn", "Input.dispatchMouseEvent",
              "Page.captureScreenshot", "Page.enable", "DOM.getDocument", "DOM.resolveNode",
              "Network.getResponseBody", "Page.getNavigationHistory",
              "Page.navigateToHistoryEntry", "Page.reload"):
        assert c.ask(m, sid) is None, m
    assert c.refused("Network.getCookies", sid)         # on no page at all
    assert not c.cut(sid)


def test_a_tab_that_shows_neo_is_lost_to_the_script_for_good():
    c = Chrome()
    sid = c.tab()
    c.go(sid, "T1", NEO)
    assert c.cut(sid)
    c.go(sid, "T1", OUT)                                # also when it leaves again
    for m in ("Runtime.evaluate", "Input.dispatchMouseEvent", "Page.captureScreenshot",
              "DOM.getDocument", "Debugger.evaluateOnCallFrame", "Network.getCookies",
              "Page.startScreencast", "Page.navigate", "Page.close", "Page.enable"):
        assert c.refused(m, sid), m
    assert c.refused("Target.closeTarget", targetId="T1")
    assert c.refused("Target.attachToTarget", targetId="T1", flatten=True)


def test_a_redirect_is_seen_without_the_scripts_help():
    # The script never turned Page reports on: ours, on the browser itself.
    c = Chrome()
    sid = c.tab()
    assert "Target.setDiscoverTargets" in [m["method"] for m in c.ours]
    kept = c.say("Target.targetInfoChanged",
                 targetInfo={"targetId": "T1", "type": "page", "url": NEO})
    assert kept is False                                # and the script is not told
    assert c.refused("Runtime.evaluate", sid) and c.cut(sid)


def test_a_popup_on_neo_is_out_of_reach():
    c = Chrome()
    c.tab()
    sid = c.attach("POP", NEO, openerId="T1")
    assert c.told is False                              # the script never hears of it
    assert c.refused("Runtime.evaluate", sid) and c.cut(sid)
    assert neo_open() == ["POP"]


RENDERER = {"Network.enable", "Network.setBypassServiceWorker"}


def _held_popup(c):
    c.tab()
    c.say("Target.attachedToTarget", sessionId="s-POP", waitingForDebugger=True,
          targetInfo={"targetId": "POP", "type": "page", "url": "", "openerId": "T1"})
    c.settle()
    return "s-POP"


def test_a_popup_held_at_its_start_does_not_wait_for_a_page_it_has_not_got():
    """A tab without an opener has no page before it is let go, so Chrome answers
    what is meant for the page only then: waiting for that was a deadlock."""
    c = Chrome()
    c.tab()
    c.silent = set(RENDERER)
    sid = _held_popup(c)
    sent = [m["method"] for m in c.ours if m.get("sessionId") == "g-POP"]
    assert RENDERER < set(sent) and "Fetch.enable" in sent
    assert c.ask("Runtime.runIfWaitingForDebugger", sid) is None
    # A late error: it is not watched as it should be, so the script loses it.
    late = next(m for m in c.ours if m.get("sessionId") == "g-POP"
                and m["method"] == "Network.setBypassServiceWorker")
    assert c.p.observe({"id": late["id"], "sessionId": "g-POP",
                        "error": {"code": -32000, "message": "busy"}}) is False
    assert c.refused("Runtime.evaluate", sid) and c.cut(sid)


def test_a_popup_held_at_its_start_still_waits_for_the_stop_on_requests():
    c = Chrome()
    c.tab()
    c.silent = {*RENDERER, "Fetch.enable"}
    sid = _held_popup(c)
    assert c.p.check({"id": 901, "method": "Runtime.runIfWaitingForDebugger",
                      "sessionId": sid}) is False


GO = "Runtime.runIfWaitingForDebugger"


def _persons_new_tab(c, tid="P"):
    c.ours.clear()
    c.say("Target.attachedToTarget", sessionId="s-" + tid, waitingForDebugger=True,
          targetInfo={"targetId": tid, "type": "page", "url": ""})
    return "s-" + tid


def _let_go(c):
    return [m.get("sessionId") for m in c.ours if m["method"] == GO]


def test_a_persons_new_tab_goes_on_once_it_is_watched_and_not_before():
    c = Chrome()
    c.tab()
    c.silent = {*RENDERER, "Fetch.enable"}
    sid = _persons_new_tab(c)
    assert not _let_go(c)                               # nothing stops its requests yet
    ask = next(m for m in c.ours if m["method"] == "Fetch.enable")
    assert c.p.observe({"id": ask["id"], "sessionId": "g-P", "result": {}}) is False
    c.settle()
    assert _let_go(c) == [sid]                          # the script did not have to say so
    c.say("Target.attachedToTarget", sessionId="s-P2", waitingForDebugger=True,
          targetInfo={"targetId": "P", "type": "page", "url": ""})
    assert _let_go(c) == [sid, "s-P2"]                  # held a second time, by a second session


def test_a_scripts_own_new_tab_is_left_for_the_script_to_let_go():
    c = Chrome()
    _held_popup(c)
    assert "Fetch.enable" in [m["method"] for m in c.ours] and not _let_go(c)


@pytest.mark.parametrize("answer", ["none", "error"])
def test_a_persons_new_tab_that_cannot_be_watched_goes_on_without_the_script(monkeypatch, answer):
    c = Chrome()
    mine = c.tab()
    (c.silent if answer == "none" else c.fails).add("Fetch.enable")
    sid = _persons_new_tab(c)
    if answer == "none":
        c.p.tick()
        c.settle()
        assert not c.cut(sid)                           # it gets its moment
        monkeypatch.setattr(bb, "PERSON_SECS", -1.0)
        c.p.tick()
        c.settle()
    assert c.cut(sid) and not c.cut(mine) and not _let_go(c)
    assert c.refused("Runtime.evaluate", sid)


def test_a_script_that_hung_up_holds_no_tab_of_a_person():
    c = Chrome()
    mine = c.tab()
    c.silent = {"Fetch.enable"}
    sid = _persons_new_tab(c)
    c.p.hang_up()
    c.settle()
    assert c.cut(sid) and not c.cut(mine)
    late = _persons_new_tab(c, "P2")                    # opened while the guard finishes
    assert c.cut(late)


def test_a_tab_already_running_waits_for_every_answer():
    c = Chrome()
    c.silent = {"Network.setBypassServiceWorker"}
    c.say("Target.attachedToTarget", sessionId="s-T1", waitingForDebugger=False,
          targetInfo={"targetId": "T1", "type": "page", "url": OUT})
    c.settle()
    assert c.p.check({"id": 902, "method": "Runtime.evaluate", "sessionId": "s-T1",
                      "params": {"expression": "1"}}) is False


def test_a_frame_on_neo_blocks_the_whole_tab_until_it_is_gone():
    c = Chrome()
    sid = c.tab()
    c.go(sid, "F1", NEO, parentId="T1")
    assert c.refused("Runtime.evaluate", sid)
    assert not c.cut(sid)                               # the page itself is not Neo
    c.say("Page.frameDetached", sid=sid, frameId="F1")
    assert c.ask("Runtime.evaluate", sid) is None
    # The same frame in a process of its own.
    c.attach("F2", NEO, sid=sid, kind="iframe")
    assert c.refused("Runtime.evaluate", sid)
    c.say("Target.detachedFromTarget", sid=sid, sessionId="s-F2")
    assert c.ask("Runtime.evaluate", sid) is None


def test_frames_that_were_there_before_are_asked_for():
    c = Chrome()
    sid = c.tab()
    c.silent.add("Page.getFrameTree")
    c.ours.clear()
    assert c.ask("Page.enable", sid) is None
    ours = [m for m in c.ours if m["method"] == "Page.getFrameTree"]
    assert [m["sessionId"] for m in ours] == [sid]
    tree = {"frame": {"id": "T1", "url": OUT},
            "childFrames": [{"frame": {"id": "F1", "parentId": "T1", "url": NEO}}]}
    assert c.p.observe({"id": ours[0]["id"], "sessionId": sid,
                        "result": {"frameTree": tree}}) is False
    assert c.refused("Runtime.evaluate", sid)


def test_tabs_already_on_neo_are_out_of_reach():
    first = Chrome()
    first.tab("T9", OUT)
    bb.update_tab("T9", url=NEO)
    c = Chrome()                                        # the thread's next run
    for tid in ("T9", "HUMAN"):
        sid = c.attach(tid, NEO)
        assert c.told is False and c.cut(sid)
        for m in ("Runtime.evaluate", "Page.captureScreenshot", "DOM.getDocument", "Page.reload",
                  "Accessibility.getFullAXTree", "Runtime.enable", "Runtime.addBinding",
                  "Page.addScriptToEvaluateOnNewDocument", "Page.navigate"):
            assert c.refused(m, sid, url=OUT), m
    assert neo_open() == ["T9"]                         # not the person's own


def test_neos_session_cookie_is_out_of_reach():
    c = Chrome()
    sid = c.tab()
    assert c.refused("Network.getCookies", sid, urls=[OUT, NEO])
    assert c.refused("Network.getCookies", sid, urls=[OUT])
    assert c.refused("Network.setCookie", sid, name="a", value="b", domain=".corp-a.example")
    assert c.refused("Storage.setCookies", cookies=[{"name": "a", "value": "b", "url": NEO}])
    assert c.ask("Storage.setCookies",
                 cookies=[{"name": "a", "value": "b", "domain": ".example.net"}]) is None


def test_requests_to_neo_cannot_be_read_or_answered():
    c = Chrome()
    sid = c.tab()
    assert c.say("Fetch.requestPaused", sid=sid, requestId="r1", request={"url": NEO}) is False
    for m in ("fulfillRequest", "continueRequest", "failRequest", "getResponseBody",
              "takeResponseBodyAsStream", "continueWithAuth", "continueResponse"):
        assert c.refused("Fetch." + m, sid, requestId="r1"), m
    c.say("Network.requestWillBeSent", sid=sid, requestId="n1", request={"url": NEO})
    assert c.refused("Network.getResponseBody", sid, requestId="n1")
    c.say("Fetch.requestPaused", sid=sid, requestId="r2", request={"url": OUT})
    assert c.refused("Fetch.continueRequest", sid, requestId="r2", url=NEO)
    assert c.ask("Fetch.fulfillRequest", sid, requestId="r2", responseCode=200) is None
    assert c.refused("Network.setExtraHTTPHeaders", sid, headers={"Origin": "https://neo"})
    assert c.ask("Network.setExtraHTTPHeaders", sid, headers={"X-Shop": "1"}) is None


def test_network_reports_about_neo_stay_hidden():
    # A person's Neo tab reports to the script too, session cookie included.
    c = Chrome()
    sid, theirs = c.tab(), c.attach("HUMAN", NEO)
    for m in ("requestWillBeSent", "requestWillBeSentExtraInfo", "responseReceivedExtraInfo",
              "webSocketFrameReceived", "loadingFinished"):
        assert c.say("Network." + m, sid=theirs, requestId="h1") is False, m
    # A request to Neo from the script's own page, in either order.
    extra = {"requestId": "n1", "headers": {":authority": "neo.corp-a.example", "cookie": "x"}}
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, **extra) is False
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="n2",
                 headers={"Host": "old.corp-a.example"}) is False
    assert c.say("Network.requestWillBeSent", sid=sid, requestId="n1",
                 request={"url": NEO}) is False
    assert c.say("Network.responseReceivedExtraInfo", sid=sid, requestId="n1") is False
    # Everything else is reported as before.
    assert c.say("Network.requestWillBeSent", sid=sid, requestId="o1",
                 request={"url": OUT}) is None
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="o1",
                 headers={"cookie": "shop=1", "Host": "shop.example.net"}, associatedCookies=[
                     {"cookie": {"domain": ".example.net"}}]) is None
    assert c.say("Page.loadEventFired", sid=theirs) is False   # ended, so nothing at all


def answers(c, sid):
    """What our side answered for the script, since the last look."""
    out = [(m["method"], m["params"]) for m in c.ours if m.get("sessionId") == sid]
    c.ours.clear()
    return out


def test_a_held_request_to_neo_is_decided_for_the_script():
    c = Chrome()
    sid, theirs = c.tab(), c.attach("HUMAN", OUT)
    on = {"requestId": "r1", "request": {"url": NEO}}
    dropped = [("Fetch.failRequest", {"requestId": "r1", "errorReason": "Aborted"})]
    goes_on = [("Fetch.continueRequest", {"requestId": "r1"})]
    c.ours.clear()
    for more, want in (({"resourceType": "Image"}, dropped), ({}, dropped),
                       ({"resourceType": "Image", "responseStatusCode": 200}, dropped),
                       ({"resourceType": "Document", "responseStatusCode": 200}, dropped),
                       # a page: our own session on the tab knows if a person asked
                       ({"resourceType": "Document"}, goes_on)):
        assert c.say("Fetch.requestPaused", sid=sid, **on, **more) is False
        assert answers(c, sid) == want, more
        assert c.say("Fetch.requestPaused", sid=theirs, **on, **more) is False
        assert answers(c, theirs) == goes_on, more
    for s, how in ((sid, "CancelAuth"), (theirs, "Default")):
        assert c.say("Fetch.authRequired", sid=s, **on,
                     authChallenge={"origin": "https://neo.corp-a.example"}) is False
        assert answers(c, s) == [("Fetch.continueWithAuth", {
            "requestId": "r1", "authChallengeResponse": {"response": how}})]
    # Another site's: the script's to answer, once.
    assert c.say("Fetch.requestPaused", sid=sid, requestId="r2", request={
        "url": OUT, "headers": {"Referer": NEO, "x-url": NEO}}) is None and not answers(c, sid)
    assert c.ask("Fetch.getResponseBody", sid, requestId="r2") is None
    assert c.ask("Fetch.continueRequest", sid, requestId="r2") is None
    assert c.refused("Fetch.fulfillRequest", sid, requestId="r2", responseCode=200)
    assert c.refused("Fetch.fulfillRequest", sid, requestId="r3", responseCode=200)
    other = c.attach("T1", OUT, as_="s-again")          # nor from another session
    c.say("Fetch.requestPaused", sid=sid, requestId="r4", request={"url": OUT})
    assert c.refused("Fetch.continueRequest", other, requestId="r4")


def test_one_script_cannot_hold_back_the_whole_browser():
    c = Chrome()
    assert c.refused("Fetch.enable", patterns=[])
    assert c.refused("Fetch.enable", c.attach("B", kind="browser"), patterns=[])
    assert c.refused("Tracing.start") and c.refused("Tracing.start", c.tab())


@pytest.mark.parametrize("report", [
    {"url": NEO}, {"response": {"url": NEO}}, {"request": {"url": OUT}, "redirectResponse": {"url": NEO}},
    {"report": {"destination": "x", "url": NEO}}, {"origin": "https://neo.corp-a.example"},
    {"issue": {"details": {"cookieIssueDetails": {"cookie": {"domain": ".neo.corp-a.example"}}}}},
    {"sessions": [{"key": {"site": "https://neo.corp-a.example"}}]}])
@pytest.mark.parametrize("name", ["Network.somethingNew", "Audits.issueAdded", "Fetch.somethingNew"])
def test_any_report_that_names_neo_stays_hidden(name, report):
    c = Chrome()
    assert c.say(name, sid=c.tab(), **report) is False


def test_a_report_waits_until_its_address_is_known():
    c = Chrome()
    sid = c.tab()
    worker = c.attach("W", OUT + "w.js", sid=sid, kind="worker")
    answer = {"headers": {"x": "1"}, "cookiePartitionKey": {"topLevelSite": "https://example.net"}}
    host = {"Host": "shop.example.net"}
    for n, (first, then) in enumerate(((sid, worker), (worker, sid), (sid, sid))):
        ok, neo = f"ok{n}", f"neo{n}"
        for rid in (ok, neo):
            assert c.say("Network.responseReceivedExtraInfo", sid=first, requestId=rid, **answer) is False
            assert c.refused("Network.getResponseBody", first, requestId=rid)
        assert c.p.inbox() == []
        assert c.say("Network.requestWillBeSent", sid=then, requestId=ok, request={"url": OUT}) is None
        assert [(m["sessionId"], m["params"]["requestId"]) for m in c.p.inbox()] == [(first, ok)]
        assert c.say("Network.requestWillBeSent", sid=then, requestId=neo, request={"url": NEO}) is False
        assert c.say("Network.dataReceived", sid=first, requestId=neo) is False
        assert c.say("Network.dataReceived", sid=first, requestId=ok) is None
        assert c.say("Network.responseReceived", sid=then, requestId=ok, response={"url": OUT}) is None
        assert c.p.inbox() == []                  # and once only
    # On its way to Neo after all, and back again: hidden from then on.
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="ok0", headers=host) is None
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="ok0", headers={}) is False
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="ok0", headers={
        "Host": "neo.corp-a.example"}) is False
    assert c.refused("Network.getResponseBody", sid, requestId="ok0")
    assert c.say("Network.responseReceivedExtraInfo", sid=sid, requestId="ok0", **answer) is False
    assert c.say("Network.requestWillBeSent", sid=sid, requestId="ok0", request={"url": OUT}) is False
    # First heard of when Neo has sent it on elsewhere.
    assert c.say("Network.requestWillBeSent", sid=sid, requestId="back", request={"url": OUT},
                 redirectResponse={"url": NEO}) is False
    assert c.say("Network.responseReceived", sid=sid, requestId="back", response={"url": OUT}) is False
    # One to a site next to Neo's lists the cookies of Neo that stay at home: that
    # list is not for the script, but the request is none to Neo.
    near = {"requestId": "near", "request": {"url": "https://shop.corp-a.example/"}}
    assert c.say("Network.requestWillBeSent", sid=sid, **near) is None
    assert c.say("Network.requestWillBeSentExtraInfo", sid=sid, requestId="near", headers={
        "Host": "shop.corp-a.example"}, associatedCookies=[{"blockedReasons": ["DomainMismatch"], "cookie": {
            "name": "vulcan_session", "value": "v", "domain": "neo.corp-a.example"}}]) is False
    assert c.say("Network.responseReceived", sid=sid, requestId="near", response=near["request"]) is None
    assert c.say("Network.loadingFinished", sid=sid, requestId="near") is None
    # A report that names only the page it is about says nothing of the request.
    assert c.say("Audits.issueAdded", sid=sid, issue={"details": {
        "sourceCodeLocation": {"url": OUT}, "request": {"requestId": "new"}}}) is False
    assert c.say("Network.dataReceived", sid=sid, requestId="new") is False


def test_too_many_waiting_reports_are_let_go(monkeypatch):
    monkeypatch.setattr(bb, "_UNSURE_MAX", 2)
    c = Chrome()
    sid = c.tab()
    for rid in ("a", "b", "c"):
        assert c.say("Network.responseReceivedExtraInfo", sid=sid, requestId=rid, headers={}) is False
    for rid in ("a", "b", "c"):
        assert c.say("Network.requestWillBeSent", sid=sid, requestId=rid, request={"url": OUT}) is None
    assert [m["params"]["requestId"] for m in c.p.inbox()] == ["b", "c"]


def test_a_page_with_neo_in_it_tells_nothing_of_its_requests():
    c = Chrome()
    sid = c.tab()
    c.say("Page.frameNavigated", sid=sid, frame={"id": "F", "parentId": "T1", "url": NEO})
    c.ours.clear()
    assert c.say("Network.requestWillBeSent", sid=sid, requestId="n", request={"url": OUT}) is False
    assert c.say("Fetch.requestPaused", sid=sid, requestId="f", request={"url": OUT}) is False
    assert answers(c, sid) == [("Fetch.continueRequest", {"requestId": "f"})]


def test_a_tab_of_neo_is_listed_without_its_name():
    c = Chrome()
    c.ask("Target.setDiscoverTargets", discover=True)

    def told(url, title, reply):
        info = {"targetId": "H", "type": "page", "url": url, "title": title}
        out = c.p.observe({"id": 5, "result": {"targetInfos": [info]}} if reply else
                          {"method": "Target.targetInfoChanged", "params": {"targetInfo": info}})
        sent = c.p.inbox()
        if out is None:
            return url, title
        assert out is False and len(sent) == 1
        t = sent[0]["result"]["targetInfos"][0] if reply else sent[0]["params"]["targetInfo"]
        assert t["targetId"] == "H" and t["type"] == "page"
        return t["url"], t["title"]
    for reply in (True, False):
        assert told(OUT, "Shop", reply) == (OUT, "Shop")
        assert told(NEO, "Approve: pay Bob", reply) == ("", "")
        assert told(OUT, "Approve: pay Bob", reply) == (OUT, "")     # the title comes later
        assert told(OUT, "Shop", reply) == (OUT, "Shop")


@pytest.mark.parametrize("method", ["Fetch.requestPaused", "Target.targetInfoChanged", "Page.loadEventFired"])
def test_a_report_nobody_could_look_at_is_not_handed_over(method):
    """... and nothing after it is: what the policy missed it cannot make up for."""
    a, client = socket.socketpair()
    b, upstream = socket.socketpair()

    def broken(msg):
        if msg["method"] == method:
            raise RuntimeError
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        client, upstream, lambda m: None, broken, bb.refusal_frame))
    t.start()
    try:
        b.sendall(b"HTTP/1.1 101 x\r\n\r\n" + b"".join(cdp_filter.encode(json.dumps(
            {"method": m, "params": {"title": "Approve: pay Bob"}}).encode())
            for m in ("Test.before", method, "Test.after")))
        a.settimeout(5)
        got = _all_of(a)                                # to the end of the connection
        assert b"Test.before" in got and got.count(b"pay Bob") == 1
        assert method.encode() not in got and b"Test.after" not in got
        t.join(5)
        assert not t.is_alive()
    finally:
        for x in (a, b, client, upstream):
            x.close()


def test_a_report_nobody_could_look_at_does_not_cut_the_end_short():
    """The script is gone and the policy still holds something: a fault in one
    message must not have the browser send on what is held."""
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    told, over = [], []

    def observe(msg):
        told.append(msg.get("id"))
        if msg.get("id") == 1:
            raise RuntimeError
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, lambda m: None, observe, bb.refusal_frame), kwargs={
        "hang_up": lambda: over.append(1), "hung_up": lambda: 2 in told})
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 x\r\n\r\n")
        script.settimeout(5)
        assert b"101" in script.recv(200)
        script.close()
        chrome.sendall(cdp_filter.encode(b'{"id":1}'))
        t.join(.5)
        assert t.is_alive() and told == [1] and over == [1]
        chrome.sendall(cdp_filter.encode(b'{"id":2}'))
        t.join(5)
        assert not t.is_alive()
    finally:
        for x in (script, chrome, a, b):
            x.close()


def test_no_way_around_the_policy():
    c = Chrome()
    sid = c.tab()
    assert c.refused("Target.sendMessageToTarget", sessionId=sid, message="{}")
    assert c.refused("Target.exposeDevToolsProtocol", targetId="T1")
    assert c.refused("Page.disable", sid)
    assert isinstance(c.p.check({"id": bb._OWN_ID + 5, "method": "Page.enable"}), str)
    assert c.refused("Runtime.evaluate", "never-seen") and c.refused("Fetch.enable", "never-seen")
    # Turning our tab reports off is answered, and ours come straight back on.
    c.ours.clear()
    c.ask("Target.setDiscoverTargets", discover=False)
    assert [m["params"] for m in c.ours] == [{"discover": True}]


@pytest.mark.parametrize("source", ["window.ran = 1", "'use strict'; window.ran = 1"])
def test_an_init_script_stops_on_neo_and_runs_elsewhere(source):
    c = Chrome()
    out = c.ask("Page.addScriptToEvaluateOnNewDocument", c.tab(), source=source)
    got = out["params"]["source"]
    assert got.endswith(source) and out["id"] == c.n
    if not shutil.which("node"):
        pytest.skip("no node to run the script with")
    js = ("const vm=require('vm');const r={};for(const o of %s){const h=o==='null'?'':new URL(o).hostname;"
          "const w={self:{origin:o},document:{domain:h}};w.window=w;try{vm.runInNewContext(%s,w)}catch(e){if(e!==0)throw e}r[o]=w.ran||0}"
          "console.log(JSON.stringify(r))")
    on = ["https://neo.corp-a.example", "https://old.corp-a.example",
          "https://dev.corp-a.example:8443", "http://localhost:8443", "http://127.0.0.1:1",
          "http://[::1]:8443"]
    off = ["https://shop.example.net", "null", "https://neo.corp-a.example.evil.example",
           "https://shop.apps.neo.corp-a.example"]
    r = json.loads(subprocess.run(["node", "-e", js % (json.dumps(on + off), json.dumps(got))],
                                  capture_output=True, text=True, check=True, timeout=30).stdout)
    assert r == {**{o: 0 for o in on}, **{o: 1 for o in off}}


def test_an_empty_init_script_is_left_alone():
    # Playwright's own, for its separate world.
    c = Chrome()
    assert c.ask("Page.addScriptToEvaluateOnNewDocument", c.tab(), source="",
                 worldName="util") is None


# ── a script's tab on Neo: no card is approved until it is gone ─────────────

def neo_open() -> list[str]:
    return [t["id"] for t in bb.neo_tabs_open()]


@pytest.mark.parametrize("how", ["session", "browser"])
def test_another_connection_loses_the_tab_too(how):
    first = Chrome()
    first.tab()
    c = Chrome(lease=first.lease)                       # same run, second connection
    sid = c.attach("T1", OUT)
    assert not c.cut(sid)
    if how == "session":
        c.go(sid, "T1", NEO)
    else:
        c.say("Target.targetInfoChanged", targetInfo={"targetId": "T1", "type": "page", "url": NEO})
    assert c.cut(sid) and neo_open() == ["T1"]
    c.say("Target.targetDestroyed", targetId="T1")
    assert neo_open() == []


def test_a_tab_of_another_thread_s_script_is_on_record_too():
    Chrome(task=8).tab("T8")
    c = Chrome(task=7)
    c.say("Target.targetInfoChanged", targetInfo={"targetId": "T8", "type": "page", "url": NEO})
    assert neo_open() == ["T8"] and not c.cut("s-T8")


def test_no_run_end_closes_a_tab_on_neo():
    c = Chrome()
    c.go(c.tab(), "T1", NEO)
    c.tab("T2")
    bb.mark_review("T2")
    c.tab("T3")
    assert [t["id"] for t in bb.release(c.lease["id"])] == ["T3"]
    assert neo_open() == ["T1"]
    # A tab kept from an earlier run is watched like any other.
    nxt = Chrome()
    sid = nxt.attach("T2", OUT)
    assert nxt.wants("T2", NEO) == ["Fetch.failRequest"] and not nxt.cut(sid)


def test_a_script_tab_that_leaves_neo_is_off_the_record():
    c = Chrome()
    sid = c.tab()
    bb.note_human("T1")
    c.go(sid, "T1", NEO)
    assert neo_open() == ["T1"] and bb.script_holds_chrome(ANN, OWNERS.get)
    c.say("Target.targetInfoChanged", targetInfo={"targetId": "T1", "type": "page", "url": OUT})
    assert neo_open() == []


def test_a_neo_tab_no_script_was_ever_on_is_not_on_the_record():
    c = Chrome()
    c.attach("HUMAN", NEO)
    bb.adopt_tab(task=7, requester=ANN, target_id="PANE", surface="device", device_id="mac-1",
                 url=NEO, human_session=True)
    c.attach("PANE", NEO)
    assert c.cut("s-HUMAN", "s-PANE") and neo_open() == []


# ── stopped before it loads: our own session on each tab ────────────────────

def pane_tab(c, hand=""):
    """The pane opened it and the script drives it; ``hand``: what a person did."""
    bb.adopt_tab(task=7, requester=ANN, target_id="P1", surface="device", device_id="mac-1",
                 url=OUT, human_session=hand == "signed_in")
    if hand in ("tapped", "typed"):
        bb.note_human("P1", signed_in=hand == "typed")
    c = Chrome(lease=c.lease)
    return c, c.attach("P1", OUT)


def test_commands_wait_until_the_tab_is_watched():
    c = Chrome()
    c.silent.add("Fetch.enable")
    assert c.ask("Target.createTarget", url="about:blank") is None
    c.p.observe({"id": c.n, "result": {"targetId": "T1"}})
    c.settle()
    sid = c.attach("T1", "about:blank")
    assert c.ask("Runtime.evaluate", sid) is False
    on = next(m for m in c.ours if m["method"] == "Fetch.enable")
    pats = {p["urlPattern"] for p in on["params"]["patterns"]}
    assert {"*://neo.corp-a.example/*", "*://neo.corp-a.example:*/*", "*://old.corp-a.example/*",
            "*://neo.corp-a.example./*", "*://*@neo.corp-a.example/*", "*://localhost:*/*",
            "*://127.*/*"} <= pats
    assert "Network.setBypassServiceWorker" in [m["method"] for m in c.ours]
    c.p.observe({"id": on["id"], "result": {}})
    late, = c.p.released()
    assert late["method"] == "Runtime.evaluate" and c.p.check(late) is None


@pytest.mark.parametrize("broken", ["Target.attachToTarget", "Fetch.enable",
                                    "Network.setBypassServiceWorker"])
def test_a_tab_that_cannot_be_watched_is_not_driven(broken):
    c = Chrome()
    c.fails.add(broken)
    assert c.ask("Target.createTarget", url="about:blank") is None
    c.p.observe({"id": c.n, "result": {"targetId": "T1"}})
    c.settle()
    assert c.refused("Runtime.evaluate", c.attach("T1", "about:blank"))


def test_a_page_of_neo_is_stopped_before_it_loads():
    c = Chrome()
    sid = c.tab()
    assert c.wants("T1", NEO) == ["Fetch.failRequest"]
    # The tab is still on its own page, so what the script sent meanwhile is harmless.
    assert c.ask("Runtime.evaluate", sid) is None and not c.cut(sid)
    assert c.wants("T1", "http://127.x.example/") == ["Fetch.continueRequest"]
    bb.note_human("T1")
    assert c.wants("T1", NEO, frame="F1") == ["Fetch.failRequest"]  # a frame is never a person's


@pytest.mark.parametrize("hand", ["", "tapped", "typed", "signed_in"])
def test_a_person_takes_a_tab_to_neo_and_the_script_stays_behind(hand):
    c, sid = pane_tab(Chrome(), hand)
    second = c.attach("P1", OUT, as_="s2-P1")
    c.silent.add("Runtime.evaluate")                    # the page is busy with what was sent
    did = c.wants("P1", NEO)
    if not hand:
        assert did == ["Fetch.failRequest"] and neo_open() == []
        return
    # On record and cut off first; the tab goes nowhere while old commands run.
    assert did == ["Target.detachFromTarget"] * 2 + ["Fetch.failRequest", "Runtime.evaluate"]
    assert c.cut(sid, second) and neo_open() == ["P1"]
    assert bb.script_holds_chrome(ANN, OWNERS.get)
    assert c.refused("Runtime.evaluate", sid) and c.refused("Page.navigate", second, url=OUT)
    through = c.ours[-1]
    assert c.wants("P1", NEO, rid="r2") == ["Fetch.failRequest"]    # they try again: not yet
    c.ours.clear()
    c.p.observe({"id": through["id"], "result": {}})
    c.settle()
    assert [m["method"] for m in c.ours] == ["Page.navigate", "Target.detachFromTarget"]
    assert c.ours[0]["params"] == {"url": NEO}
    bb.release(c.lease["id"])
    assert neo_open() == ["P1"] and bb.script_holds_chrome(ANN, OWNERS.get) == "neo_tab"


def test_a_form_a_person_sends_to_neo_is_theirs_to_send_again():
    c, sid = pane_tab(Chrome(), "typed")
    did = c.wants("P1", NEO, method="POST")
    assert "Page.navigate" not in did and "Fetch.failRequest" in did and c.cut(sid)


def test_no_record_no_neo(monkeypatch):
    c, sid = pane_tab(Chrome(), "tapped")

    def full(*a):
        raise OSError("disk full")
    monkeypatch.setattr(bb, "neo_bound", full)
    did = c.wants("P1", NEO)
    assert did[-1] == "Fetch.failRequest" and "Page.navigate" not in did and c.cut(sid)


def test_a_tab_that_was_on_neo_cannot_be_sent_back_there_unseen():
    c = Chrome()
    c.history["T1"] = [NEO, OUT]
    c.tab()
    assert "Page.resetNavigationHistory" in [m["method"] for m in c.ours]


def test_our_session_is_out_of_the_scripts_reach():
    c = Chrome()
    sid = c.tab()
    assert c.refused("Fetch.disable", "g-T1")
    assert c.refused("Target.detachFromTarget", sessionId="g-T1")
    assert c.ask("Fetch.disable", sid) is None          # its own is its own
    # A session the script asks for itself is still reported to it.
    assert c.ask("Target.attachToTarget", targetId="T1", flatten=True) is None
    c.attach("T1", OUT, as_="second")
    assert c.told is None
    assert c.say("Target.detachedFromTarget", sessionId="second", targetId="T1") is None
    # Lose ours, and the script loses the tab.
    assert c.say("Target.detachedFromTarget", sessionId="g-T1", targetId="T1") is False
    assert c.refused("Runtime.evaluate", sid)


def test_a_persons_tab_may_go_to_neo_and_only_the_script_notices():
    c = Chrome()
    sid = c.attach("HUMAN", OUT)
    assert "Page.stopLoading" not in [m["method"] for m in c.ours]
    did = c.wants("HUMAN", NEO)
    assert did == ["Target.detachFromTarget", "Fetch.continueRequest", "Target.detachFromTarget"]
    assert c.cut(sid) and neo_open() == []


# ── the server's own check, once a minute ───────────────────────────────────

class Tabs:
    """The pane's tab list: only what the check asks of it."""
    def get(self, *a):
        return None

    def __getattr__(self, name):
        return lambda *a, **k: []


def tick(shows, due=()):
    """One check. ``shows``: what the device says about each tab. Returns the
    tabs it closed."""
    from neo.web import browser_broker_glue as glue
    shut = []

    async def close_unlisted(t):
        shut.append(t["id"])
        return True

    async def look(tabs):
        return {t["id"]: shows.get(t["id"]) for t in tabs}

    async def close(_task, _who, tid, _why):
        shut.append(tid)
        return True

    async def nothing(*a):
        return False
    asyncio.run(glue.sync_tick(Tabs(), close, close_unlisted, nothing, look=look))
    return shut


def left_on_neo(person=False):
    c = Chrome()
    sid = c.tab()
    if person:
        bb.note_human("T1")
    c.go(sid, "T1", NEO)
    bb.release(c.lease["id"])
    bb.tab_closed("T1", "lease_end")                    # the run's end; nobody confirmed it
    assert neo_open() == ["T1"]


@pytest.mark.parametrize("person", [False, True])
def test_a_tab_left_on_neo_blocks_a_tap_until_the_browser_says_it_is_gone(person):
    left_on_neo(person)
    assert bb.script_holds_chrome(ANN, OWNERS.get) == "neo_tab"
    assert not bb.script_holds_chrome(BOB, OWNERS.get)
    for shows in (None, {"url": NEO}, {"url": "https://sh\u200bop.example.net/"}):
        assert tick({"T1": shows}) == [] and neo_open() == ["T1"]   # never closed for them
    assert tick({"T1": {}}) == []
    assert not bb.script_holds_chrome(ANN, OWNERS.get)


def test_a_tab_that_left_neo_clears_the_record():
    left_on_neo()
    assert tick({"T1": {"url": OUT}}) == [] and neo_open() == []


@pytest.mark.parametrize("shows,shut", [
    ({"url": OUT}, ["T1"]), ({"url": NEO}, []), ({"url": "https://sh\u200bop.example.net/"}, []),
    (None, []), ({}, [])])
def test_the_minute_check_never_closes_a_tab_that_is_or_may_be_on_neo(monkeypatch, shows, shut):
    # The store still says it shows the shop: only the browser knows better.
    c = Chrome()
    c.tab()
    bb.release(c.lease["id"])
    due = bb.get_tab("T1")
    monkeypatch.setattr(bb, "sweep", lambda **k: [{**due, "closing": "idle"}])
    assert tick({"T1": shows}) == shut


def test_a_closing_asks_the_browser_where_the_tab_is_first():
    srv = socket.create_server(("127.0.0.1", 0))
    at, got = {"T1": NEO, "T2": OUT}, []
    c = Chrome()
    c.tab("T1")
    c.tab("T2")

    def serve():
        from websockets.sync.server import serve as ws_serve

        def one(ws):
            for raw in ws:
                m = json.loads(raw)
                got.append((m["method"], m["params"]["targetId"]))
                ws.send(json.dumps({"id": m["id"], "result": {"targetInfo": {
                    "targetId": m["params"]["targetId"], "type": "page",
                    "url": at[m["params"]["targetId"]]}}}))
        box.append(ws_serve(one, sock=srv))
        box[0].serve_forever()
    box: list = []
    threading.Thread(target=serve, daemon=True).start()
    try:
        bb.close_targets(f"ws://127.0.0.1:{srv.getsockname()[1]}/", None, ["T1", "T2"])
    finally:
        box[0].shutdown()
    assert ("Target.closeTarget", "T2") in got and ("Target.closeTarget", "T1") not in got
    assert neo_open() == ["T1"]


# ── a script's tab that goes to Neo by itself, after the script is gone ──────

def left_behind(gone=False):
    c = Chrome()
    c.tab()
    bb.release(c.lease["id"])
    bb.tab_closed("T1", "lease_end", gone=gone)
    return c


def test_a_tab_the_browser_closed_is_not_asked_about():
    left_behind(gone=True)
    assert bb.left_behind(ANN, OWNERS.get) == []
    c = left_behind()
    assert [t["id"] for t in bb.left_behind(ANN, OWNERS.get)] == ["T1"]
    c.say("Target.targetDestroyed", targetId="T1")
    assert bb.left_behind(ANN, OWNERS.get) == []


def test_the_look_answers_for_the_tabs_a_tab_opened_too(monkeypatch):
    from neo.web.routes import browser_session as bs

    async def one(who, dev, method, target_id=None):
        return {"targetInfos": [{"targetId": "T1", "url": OUT},
                                {"targetId": "T3", "url": NEO, "openerId": "T2"},
                                {"targetId": "T2", "url": OUT, "openerId": "T1"},
                                {"targetId": "X", "url": NEO}]}
    monkeypatch.setattr(bs, "_bridge_target", one)
    monkeypatch.setattr(bs, "_devices", lambda: SimpleNamespace(get_device=lambda d: {"id": d}))
    monkeypatch.setattr(bs, "_device_or_none", lambda who, dev: {"id": dev})
    row = {"id": "T1", "surface": "device", "requester": ANN, "device_id": "mac-1"}
    assert set(asyncio.run(bs._broker_look([row]))) == {"T1", "T2", "T3"}


# ── the ways round that end in a page of Neo without a request ───────────────

@pytest.mark.parametrize("method,params", [
    ("Page.setDocumentContent", {"frameId": "T1", "html": "x"}),
    ("Debugger.evaluateOnCallFrame", {"callFrameId": "1", "expression": "1"}),
    ("Debugger.setScriptSource", {"scriptId": "1", "scriptSource": "1"}),
    ("Debugger.setBreakpointByUrl", {"lineNumber": 0, "url": "x", "condition": "fetch('/x')"}),
    ("Runtime.runScript", {"scriptId": "1"}), ("Network.loadNetworkResource", {"url": NEO}),
    ("DOM.setOuterHTML", {"nodeId": 1, "outerHTML": "x"}),
    ("Page.navigate", {"url": "javascript:fetch('/api/approve')"}),
    *(("Network.setExtraHTTPHeaders", {"headers": {h: "x"}}) for h in (
        "Origin", "Referer", "Sec-Purpose", "Purpose", "Sec-Fetch-Site"))])
def test_a_command_that_could_act_on_whatever_page_is_there_is_refused(method, params):
    c = Chrome()
    assert c.refused(method, c.tab(), **params)


@pytest.mark.parametrize("method,key", [
    ("Runtime.evaluate", "expression"), ("Runtime.callFunctionOn", "functionDeclaration"),
    ("Page.addScriptToEvaluateOnNewDocument", "source"),
    ("Page.reload", "scriptToEvaluateOnLoad")])
def test_script_text_carries_its_own_check_of_where_it_runs(method, key):
    out = bb._only_off_neo(method, {key: "function(){return 1}"}, {"neo.corp-a.example"})
    assert r"neo\.corp\-a\.example" in out[key] and "return 1" in out[key]


def test_a_tab_whose_watcher_never_answers_ends_in_a_refusal(monkeypatch):
    c = Chrome()
    c.silent = {"Fetch.enable"}
    clock = [1000.0]
    monkeypatch.setattr(bb.time, "monotonic", lambda: clock[0])
    sid = c.attach("P9", OUT)
    assert c.ask("Runtime.evaluate", sid, expression="1") is False      # held, not sent
    clock[0] += bb.HOLD_SECS + 1
    c.p.tick()
    late = [m for m in c.p.inbox() if m.get("id") == c.n]
    assert late and "refused" in late[0]["error"]["message"]
    assert not c.p.released()


class Devices:
    """The paired devices, and how often each was connected to."""

    def __init__(self, monkeypatch, shows):
        from neo.web.routes import browser_session as bs
        self.bs, self.asked, self.now = bs, [], 1000.0

        async def ask(who, dev, method, target_id=None):
            self.asked.append(dev)
            tabs = shows.get(dev)
            return None if tabs is None else {"targetInfos": [
                {"targetId": k, "url": u} for k, u in tabs.items()]}
        monkeypatch.setattr(bs, "_bridge_target", ask)
        monkeypatch.setattr(bs, "_LOOK_WAIT", {})
        monkeypatch.setattr(bs, "_devices", lambda: SimpleNamespace(
            get_device=lambda d: {"id": d} if d in shows else None))
        monkeypatch.setattr(bs, "time", SimpleNamespace(
            monotonic=lambda: self.now, time=lambda: self.now))

    def look(self, *tabs):
        return asyncio.run(self.bs._broker_look([
            {"id": i, "surface": "device", "requester": ANN, "device_id": d} for i, d in tabs]))


def test_a_tab_without_a_device_is_unknown_not_gone(monkeypatch):
    d = Devices(monkeypatch, {"mac-1": {"T1": NEO}})
    assert d.look(("T0", None), ("T1", "mac-1"), ("T2", "mac-1"), ("T3", "removed")) == {
        "T0": None, "T1": {"targetId": "T1", "url": NEO}, "T2": {}, "T3": {}}
    assert d.asked == ["mac-1"]                         # one connection for both its tabs


def test_no_such_tab_on_some_other_device_says_nothing(monkeypatch):
    from neo.web.routes import browser_session as bs

    class Gone:
        def __getattr__(self, name):
            async def no(*a, **k):
                raise RuntimeError("Protocol error: No target with given id found")
            return no

    async def no_ws(*a, **k):
        return "ws://127.0.0.1:1/none"

    async def stop():
        return None
    monkeypatch.setattr(bs, "_device_for", lambda who, dev: {"cdp_url": "http://127.0.0.1:1"})
    monkeypatch.setattr(bs.browser_door, "device_ws", lambda ws: ws)
    import playwright.async_api as pa
    fake = SimpleNamespace(chromium=Gone(), stop=stop)

    class Start:
        async def start(self):
            return fake
    monkeypatch.setattr(pa, "async_playwright", Start)
    monkeypatch.setattr(bs, "_desktop_ws_endpoint", no_ws)
    ask = lambda dev: asyncio.run(bs._bridge_target(ANN, dev, "Target.getTargetInfo", "T1"))  # noqa: E731
    assert ask(None) is None and ask("mac-1") == {}


def test_a_device_that_is_off_is_asked_less_and_less(monkeypatch):
    shows = {"mac-1": None, "mac-2": {"B": OUT}}
    d = Devices(monkeypatch, shows)
    for _ in range(24 * 60):                            # a day of minute checks
        assert d.look(("T1", "mac-1"))["T1"] is None
        d.now += 60
    assert 90 < len(d.asked) <= 110                     # not 1440
    gaps = d.bs._LOOK_WAIT["mac-1"][1]
    assert gaps == d.bs.LOOK_WAIT_MAX_SECS
    d.asked.clear()
    d.look(("T1", "mac-1"), ("B", "mac-2"))
    assert "mac-2" in d.asked                           # the others are not held up
    shows["mac-1"] = {}
    d.now += 900
    assert d.look(("T1", "mac-1")) == {"T1": {}} and "mac-1" not in d.bs._LOOK_WAIT


def test_the_dead_hand_lets_go_of_a_tab_on_neo(monkeypatch):
    from neo.web.routes import browser_session as bs
    rows = [(7, {"id": i, "requester": ANN, "runtime": r, "url": u}) for i, r, u in (
        ("on_neo", "desktop", NEO), ("on_record", "desktop", OUT), ("other", "desktop", OUT),
        ("server", "server", OUT))]
    closed, let_go = [], []

    async def tick(*a, **k):
        return {}

    async def close(task, who, tid, why):
        closed.append(tid)
        return True
    monkeypatch.setattr(bs._bglue, "sync_tick", tick)
    monkeypatch.setattr(bs, "_tabs", SimpleNamespace(expired=lambda: rows))
    monkeypatch.setattr(bs, "close_tab", close)
    monkeypatch.setattr(bs, "let_go_tab", lambda task, who, tid, why: let_go.append(tid))
    monkeypatch.setattr(bs._bb, "neo_tabs_open", lambda *a: [{"id": "on_record"}])
    assert asyncio.run(bs._dead_hand_sweep()) == 2
    assert let_go == ["on_neo", "on_record"] and closed == ["other", "server"]


# ── over real sockets ──────────────────────────────────────────────────────

def _frames(sock, n, secs=5):
    sock.settimeout(secs)
    r, got = cdp_filter._Reader(sock), []
    while len(got) < n and (r.buf or True):
        got += [json.loads(p) for _f, _o, p, _raw in r.frames()]
        if len(got) < n and not r.fill():
            break
    return got


UPGRADE = b"GET /x HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"


@pytest.fixture
def door():
    """A policy's relay in front of a browser that a test plays by hand."""
    from neo.domain.app_egress_proxy import BridgeRelay
    c = Chrome()
    browser = socket.create_server(("127.0.0.1", 0))
    browser.settimeout(5)
    with BridgeRelay(f"ws://127.0.0.1:{browser.getsockname()[1]}/x", policy_factory=lambda: c.p) as relay:
        script = socket.create_connection(("127.0.0.1", int(relay.url.split(":")[2].split("/")[0])))
        script.settimeout(5)
        try:
            yield script, browser
        finally:
            script.close()
            browser.close()


def _sent(*msgs):
    return b"".join(cdp_filter.encode(json.dumps(m).encode(), masked=True) for m in msgs)


def _all_of(sock):
    got = b""
    while chunk := sock.recv(65536):
        got += chunk
    return got


@pytest.mark.parametrize("cut", [0, 9], ids=["whole", "in the middle"])
@pytest.mark.parametrize("split", [0, 30], ids=["one packet", "head in two packets"])
def test_a_command_sent_along_with_the_request_is_checked_too(door, cut, split):
    """The browser's side may take what comes in one piece with the request, so
    it must not leave Neo before the policy has seen it."""
    script, browser = door
    early = _sent({"id": 1, "method": "Storage.getCookies"}, {"id": 2, "method": "Browser.getVersion"})
    data = UPGRADE + b"\r\n" + early[:len(early) - cut]
    if split:
        script.sendall(data[:split])
        time.sleep(0.1)
    script.sendall(data[split:])
    with browser.accept()[0] as chrome:
        chrome.settimeout(5)
        asked = chrome.recv(65536)
        assert asked.endswith(b"\r\n\r\n"), "sent on unchecked"
        chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        assert b"101" in script.recv(len(b"HTTP/1.1 101 Switching Protocols\r\n\r\n"))
        if cut:
            script.sendall(early[-cut:])
        no, = _frames(script, 1)
        assert no["id"] == 1 and "Storage.getCookies" in no["error"]["message"]
        assert "Browser.getVersion" in [m["method"] for m in _frames(chrome, 1)]


def test_commands_sent_along_go_nowhere_when_the_browser_says_no(door):
    script, browser = door
    script.sendall(UPGRADE + b"\r\n" + _sent({"id": 2, "method": "Browser.getVersion"}))
    with browser.accept()[0] as chrome:
        chrome.settimeout(5)
        asked = chrome.recv(65536)
        chrome.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        assert (asked + _all_of(chrome)).endswith(b"\r\n\r\n")
        assert _all_of(script).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("head", [
    UPGRADE + b"Sec-WebSocket-Extensions : permessage-deflate\r\n",
    UPGRADE + b"X: 1\nSec-WebSocket-Extensions: permessage-deflate\r\n",
    UPGRADE + b"X: 1\rSec-WebSocket-Extensions: permessage-deflate\r\n",
    UPGRADE + b"X: 1\r\n Sec-WebSocket-Extensions: permessage-deflate\r\n",
    UPGRADE + b"X: 1\n\nPUT /json/new?https://neo.corp-a.example HTTP/1.1\r\n",
    UPGRADE + b"Content-Length: 4\r\n",
    UPGRADE + b"Transfer-Encoding: chunked\r\n",
    UPGRADE.replace(b"GET", b"PUT"),
    UPGRADE.replace(b" HTTP/1.1", b" HTTP/1.1 HTTP/1.1"),
    UPGRADE + b"X: " + b"x" * 70000,                    # never ends
], ids=["space", "lf", "cr", "folded", "second request", "body", "chunked", "put", "line", "endless"])
def test_a_request_two_readers_could_read_two_ways_reaches_no_browser(door, head):
    script, browser = door
    try:
        script.sendall(head + b"\r\n")
        answer = script.recv(100)
    except ConnectionError:                             # hung up on in the middle
        answer = b""
    assert answer == b"" or answer.startswith(b"HTTP/1.1 400")
    browser.settimeout(0.2)
    with pytest.raises(TimeoutError):
        browser.accept()


def _open(door):
    script, browser = door
    script.sendall(UPGRADE + b"Sec-WebSocket-Extensions: permessage-deflate\r\n\r\n")
    chrome = browser.accept()[0]
    chrome.settimeout(5)
    assert b"extensions" not in chrome.recv(65536).lower()
    return script, chrome


def test_what_the_browser_says_along_with_its_yes_is_read_too(door):
    """Cookies in an event that comes in one piece with the 101 answer."""
    script, chrome = _open(door)
    yes = b"HTTP/1.1 101 Switching Protocols\r\n\r\n"
    with chrome:
        chrome.sendall(yes + cdp_filter.encode(json.dumps({
            "method": "Network.responseReceivedExtraInfo", "sessionId": "s", "params": {
                "requestId": "1", "headers": {"Set-Cookie": "k=made-up"}}}).encode())
            + cdp_filter.encode(b'{"method": "Test.last"}'))
        got = b""
        while b"Test.last" not in got:
            got += script.recv(65536)
        assert got.startswith(yes) and b"made-up" not in got


@pytest.mark.parametrize("first", [0xC1, 0xA1, 0x91, 0x83, 0x8B])
@pytest.mark.parametrize("who", ["script", "browser"])
def test_a_message_that_cannot_be_read_ends_the_connection(door, first, who):
    """Compressed, or of a kind nobody knows: it is not handed on."""
    script, chrome = _open(door)
    yes = b"HTTP/1.1 101 Switching Protocols\r\n\r\n"
    with chrome:
        chrome.sendall(yes)
        assert script.recv(len(yes)) == yes
        raw = bytearray(cdp_filter.encode(b'{"id": 1, "method": "made-up"}', masked=who == "script"))
        raw[0] = first
        (script if who == "script" else chrome).sendall(raw)
        got = _all_of(chrome if who == "script" else script)
        assert bytes(raw) not in got and b"made-up" not in got


def _writes(c, rid, tid="T1"):
    """A page of Neo in this tab asks to act: what our session answers."""
    c.ours.clear()
    c.say("Fetch.requestPaused", sid="g-" + tid, requestId=rid, frameId=tid, resourceType="Fetch",
          request={"url": NEO, "method": "POST", "headers": {"Origin": "https://neo.corp-a.example"}})
    return [m["method"] for m in c.ours if m["method"].startswith("Fetch.")]


def _ours_ended(c, tid="T1"):
    return any(m["method"] == "Target.detachFromTarget"
               and m["params"]["sessionId"] == "g-" + tid for m in c.ours)


def test_our_session_outlives_the_page_it_took_off_a_tab():
    """The browser sends on what is held on a session that ends, and the last
    requests of a page taken off a tab arrive after it is gone (2 of 40 runs)."""
    c = Chrome()
    sid = c.tab()
    c.history["T1"] = [OUT, NEO]                        # it came up without a request
    c.ours.clear()
    c.go(sid, "T1", NEO)
    assert ("Page.navigate", {"url": "about:blank"}) in [(m["method"], m["params"]) for m in c.ours]
    assert not _ours_ended(c)
    c.history["T1"] = ["about:blank"]
    assert _writes(c, "late") == ["Fetch.failRequest"] and not _ours_ended(c)


def test_nothing_is_written_until_the_page_a_person_asked_for_is_there(monkeypatch):
    c = Chrome()
    sid = c.tab()
    monkeypatch.setattr(bb, "_person_on", lambda t, now: bool(t))
    c.history["T1"] = [OUT, NEO]
    c.ours.clear()
    c.go(sid, "T1", NEO)
    assert [m["params"]["url"] for m in c.ours if m["method"] == "Page.navigate"] == ["about:blank", NEO]
    c.history["T1"] = ["about:blank"]
    assert c.wants("T1", NEO, "again")[0] == "Fetch.continueRequest" and not _ours_ended(c)
    assert _writes(c, "late") == ["Fetch.failRequest"]
    c.ours.clear()
    c.go("g-T1", "T1", NEO)                             # it is there: the person's own again
    assert _ours_ended(c)


def test_a_hang_up_waits_for_the_clicks_and_looks_at_the_tabs():
    c = Chrome()
    sid = c.tab()
    assert c.ask("Input.dispatchMouseEvent", sid, type="mousePressed", x=1, y=1) is None
    click = c.n
    c.ours.clear()
    c.p.hang_up()
    assert not c.p.hung_up() and not c.p.outbox()       # the click can still land somewhere
    c.history["T1"] = [OUT, NEO]
    c.p.observe({"id": click, "sessionId": sid, "result": {}})
    assert not c.p.hung_up()
    c.settle()
    assert c.cut(sid) and not _ours_ended(c)
    assert "about:blank" in [m["params"].get("url") for m in c.ours if m["method"] == "Page.navigate"]
    assert _writes(c, "late") == ["Fetch.failRequest"]
    assert not c.p.hung_up()                            # not so soon after that
    c.p._calm = {t: v - bb.CALM_SECS for t, v in c.p._calm.items()}
    assert c.p.hung_up()


def test_a_hang_up_with_a_click_never_answered_empties_the_tab(monkeypatch):
    c = Chrome()
    sid = c.tab()
    assert c.ask("Input.dispatchMouseEvent", sid, type="mousePressed", x=1, y=1) is None
    monkeypatch.setattr(bb, "INPUT_SECS", 0.0)
    c.ours.clear()
    c.p.hang_up()
    assert not c.p.hung_up()
    c.settle()
    assert "about:blank" in [m["params"].get("url") for m in c.ours if m["method"] == "Page.navigate"]


def test_an_ordinary_hang_up_leaves_the_page_and_is_quick():
    c = Chrome()
    sid = c.tab()
    c.ours.clear()
    c.p.hang_up()
    assert not c.p.hung_up()
    c.settle()
    assert c.cut(sid) and not [m for m in c.ours if m["method"] == "Page.navigate"]
    assert c.p.hung_up()


def test_a_click_never_answered_does_not_hold_the_end_back_for_ever(monkeypatch):
    c = Chrome()
    sid = c.tab()
    assert c.ask("Input.dispatchMouseEvent", sid, type="mousePressed", x=1, y=1) is None
    now = [100.0]
    monkeypatch.setattr(bb, "time", SimpleNamespace(monotonic=lambda: now[0], time=bb.time.time))
    c.ours.clear()
    c.p.hang_up()
    assert not c.p.hung_up() and not c.p.outbox()
    now[0] += bb.INPUT_SECS + .1
    c.p.hung_up()
    c.settle()
    assert "about:blank" in [m["params"].get("url") for m in c.ours if m["method"] == "Page.navigate"]


def test_the_browser_telling_of_an_early_fetch_of_neo_ends_the_scripts_hold():
    for url, ended in ((NEO, True), (OUT, False)):
        c = Chrome()
        sid = c.tab()
        c.ours.clear()
        assert c.say("Network.requestWillBeSent", sid="g-T1", requestId="r1", type="Prefetch",
                     documentURL=OUT, request={"url": url, "headers": {}}) is False
        assert c.cut(sid) is ended


def test_the_relay_carries_the_policys_own_commands_and_ends_in_order(monkeypatch):
    """The relay of a run that is over tells the policy, and waits for it,
    while the script's connection is still open."""
    from neo.domain import app_egress_proxy as pxy
    monkeypatch.setattr(cdp_filter, "FINISH_SECS", 2.0)
    did, own = [], [{"id": 9, "method": "Our.first"}]

    def end():
        did.append("asked")
        return len(did) > 3
    pol = SimpleNamespace(
        check=lambda m: None, observe=lambda m: None, outbox=lambda: [own.pop()] if own else [],
        released=lambda: [], inbox=lambda: [], tick=lambda: None, hung_up=end,
        hang_up=lambda: did.append("told"), give_up=lambda: did.append("gave up"))
    with socket.create_server(("127.0.0.1", 0)) as chrome:
        chrome.settimeout(5)
        relay = pxy.BridgeRelay(f"ws://127.0.0.1:{chrome.getsockname()[1]}/devtools",
                                policy_factory=lambda: pol).__enter__()
        try:
            port = int(relay.url.rsplit(":", 1)[1].split("/")[0])
            script = socket.create_connection(("127.0.0.1", port), timeout=5)
            script.sendall(b"GET /devtools HTTP/1.1\r\nHost: x\r\n\r\n")
            up, _ = chrome.accept()
            up.settimeout(5)
            while b"\r\n\r\n" not in up.recv(4096):
                pass
            up.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            assert b"101" in script.recv(200)
            script.sendall(cdp_filter.encode(b'{"id":1,"method":"Theirs"}', masked=True))
            assert {m["method"] for m in _frames(up, 2)} == {"Theirs", "Our.first"}
            assert did == []
        finally:
            relay.__exit__(None, None, None)
        assert did == ["told", "asked", "asked", "asked"]
        script.close(), up.close()


@pytest.mark.parametrize("when", ["before its head", "while the browser is dialled"])
def test_a_connection_that_comes_as_the_run_ends_gets_no_session(monkeypatch, when):
    from neo.domain import app_egress_proxy as pxy
    made, dialling, go = [], threading.Event(), threading.Event()
    real = socket.create_connection

    def dial(dest, *a, **k):
        dialling.set()
        assert go.wait(10)
        return real(dest, *a, **k)
    monkeypatch.setattr(pxy.socket, "create_connection", dial)
    with socket.create_server(("127.0.0.1", 0)) as chrome:
        chrome.settimeout(.5)
        relay = pxy.BridgeRelay(f"ws://127.0.0.1:{chrome.getsockname()[1]}/x",
                                policy_factory=lambda: made.append(1) or Chrome().p).__enter__()
        script = real(("127.0.0.1", int(relay.url.rsplit(":", 1)[1].split("/")[0])), timeout=5)
        try:
            if when == "before its head":
                script.sendall(UPGRADE[:20])
                time.sleep(.2)                          # accepted, and being read
                go.set()
                relay.__exit__(None, None, None)
                script.sendall(UPGRADE[20:] + b"\r\n")
            else:
                script.sendall(UPGRADE + b"\r\n")
                assert dialling.wait(5)
                relay.__exit__(None, None, None)
                go.set()
            assert _all_of(script) == b""               # hung up on, no answer
            assert made == []
        finally:
            go.set()
            script.close()


def test_a_script_that_never_reads_is_cut_off(monkeypatch):
    """Its unread messages fill the line; the upkeep behind it has to go on."""
    monkeypatch.setattr(cdp_filter, "SEND_SECS", .5, raising=False)
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    over = []
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, lambda m: None, lambda m: None, bb.refusal_frame), kwargs={
        "hang_up": lambda: over.append(1), "hung_up": lambda: True})
    t.start()
    try:
        chrome.settimeout(5)
        big = cdp_filter.encode(json.dumps({"method": "Runtime.consoleAPICalled",
                                            "params": {"text": "x" * 8_000_000}}).encode())
        try:
            chrome.sendall(b"HTTP/1.1 101 x\r\n\r\n" + big)
        except OSError:
            pass
        t.join(10)
        assert not t.is_alive() and over == [1]
    finally:
        for x in (script, chrome, a, b):
            x.close()


def test_a_script_that_reads_a_little_does_not_stop_the_upkeep(monkeypatch):
    """Many small messages, each one taken just in time."""
    monkeypatch.setattr(cdp_filter, "SEND_SECS", .5, raising=False)

    class Slow:
        def settimeout(self, secs):
            self.secs = secs

        def sendall(self, data):
            time.sleep(min(.2, self.secs))
            if self.secs < .2:
                raise TimeoutError
    out = cdp_filter._Script(Slow())
    with pytest.raises(TimeoutError):
        for _ in range(10):
            out.sendall(b"x")


def test_a_script_that_reads_late_still_gets_a_large_answer_whole():
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, lambda m: None, lambda m: None, bb.refusal_frame))
    t.start()
    data = json.dumps({"id": 1, "result": {"data": "x" * 40_000_000}}).encode()
    send = threading.Thread(target=chrome.sendall, daemon=True, args=(
        b"HTTP/1.1 101 x\r\n\r\n" + cdp_filter.encode(data),))
    send.start()
    try:
        script.settimeout(30)
        assert script.recv(16) == b"HTTP/1.1 101 x\r\n"
        assert script.recv(2) == b"\r\n"
        time.sleep(1)
        r = cdp_filter._Reader(script)
        got = []
        while not got and r.fill():
            got = list(r.frames())
        assert got[0][2] == data
    finally:
        for x in (script, chrome, a, b):
            x.close()


class Pieces:
    """A socket that has ``data`` to read, as one gets it: in small parts."""

    def __init__(self, data):
        self.data, self.at = data, 0

    def recv(self, n):
        self.at += n
        return self.data[self.at - n:self.at]


def test_a_large_message_is_read_in_one_go_not_again_with_every_part():
    def cost(size):
        frame = cdp_filter.encode(b"x" * size, masked=True)
        r, n = cdp_filter._Reader(Pieces(frame)), 0
        began = time.thread_time()
        while r.fill():
            n += sum(len(p) for _f, _o, p, _raw in r.frames())
        assert n == size
        return time.thread_time() - began
    # 16 times the data: about 16 times the work, not 256 times.
    small = min(cost(4_000_000) for _ in range(3))
    assert cost(64_000_000) < 70 * max(small, .002)


@pytest.mark.parametrize("parts", [1, 3], ids=["one frame", "in parts"])
@pytest.mark.parametrize("who", ["script", "browser"])
def test_a_message_over_the_limit_ends_the_connection(monkeypatch, parts, who):
    monkeypatch.setattr(cdp_filter, "_MAX_MSG", 1000)
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    seen = []
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, seen.append, seen.append, bb.refusal_frame))
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 x\r\n\r\n")
        script.settimeout(5)
        assert b"101" in script.recv(200)
        data = json.dumps({"id": 1, "method": "x" * 1200}).encode()
        cut = len(data) // parts + 1
        for i in range(parts):
            f = bytearray(cdp_filter.encode(data[i * cut:(i + 1) * cut], 0 if i else 1,
                                            masked=who == "script"))
            f[0] = (0 if i else 1) | (0x80 if i == parts - 1 else 0)
            try:
                (script if who == "script" else chrome).sendall(f)
            except OSError:                             # hung up on already
                break
        t.join(5)
        assert not t.is_alive() and seen == []
    finally:
        for x in (script, chrome, a, b):
            x.close()


def test_neos_address_is_not_guessed_while_the_settings_cannot_be_read(monkeypatch):
    from neo.core import org_config, public_urls
    monkeypatch.setattr(org_config, "readable", lambda db=None: False)
    assert "neo.corp-a.example" in public_urls.neo_hosts()
    with pytest.raises(public_urls.SettingsUnreadable):
        public_urls.neo_hosts(strict=True)
    assert bb.shows_neo(OUT)                            # cannot tell: not a tab to close


def test_nothing_is_let_through_while_neos_address_is_not_known(monkeypatch, local_site):
    from neo.core import org_config, public_urls
    from neo.domain import app_egress_proxy as pxy, app_service, org_apps
    spec = {"name": "Shop", "login_url": "https://shop.corp-b.example/",
            "egress_domains": ["corp-b.example"]}
    before = org_apps.validate_spec(spec)
    real = socket.create_connection
    monkeypatch.setattr(pxy, "resolve_public", lambda h, p: ("93.184.215.14", p))
    monkeypatch.setattr(pxy.socket, "create_connection", lambda dest, *a, **k: real(
        dest if dest[0] == "127.0.0.1" else ("127.0.0.1", local_site), *a, **k))
    with pxy.EgressProxy({"corp-b.example"}) as p:
        port = int(p.url.rsplit(":", 1)[1])
        assert _asks(port, "shop.corp-b.example") == 200
        monkeypatch.setattr(org_config, "readable", lambda db=None: False)
        assert _asks(port, "shop.corp-b.example") == 403
    with pytest.raises(public_urls.SettingsUnreadable):
        org_apps._protected_hosts()
    with pytest.raises(public_urls.SettingsUnreadable):     # no unit without the names
        app_service.egress_unit_text("shop", spec, port=18800)
    new = [e for e in org_apps.validate_spec(spec) if e not in before]
    assert len(new) == 1 and "cannot be read" in new[0]


def test_the_upkeep_goes_on_while_only_a_tab_on_neo_is_left(monkeypatch):
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs._bb, "open_tabs", lambda: [])
    for left in ([], [{"id": "T1"}]):
        monkeypatch.setattr(bs._bb, "neo_tabs_open", lambda: left)
        assert bs._broker_has_open() is bool(left)


def test_a_tab_given_up_on_is_on_record():
    c = Chrome()
    sid = c.tab()
    c.silent.add("Page.navigate")
    c.history["T1"] = [OUT, NEO]
    c.go(sid, "T1", NEO)
    c.p.hang_up()
    c.p.hung_up()
    c.settle()
    assert not c.p.hung_up()
    bb.neo_tab_gone("T1")
    c.p.give_up()
    assert "T1" in [t["id"] for t in bb.neo_tabs_open()]


@pytest.mark.parametrize("how", ["gone", "close", "binary"])
def test_the_pump_finishes_with_the_browser_after_the_script_ends(how):
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    said, told, over = [{"id": 9, "method": "Our.last"}], [], []
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, lambda m: None, told.append, bb.refusal_frame), kwargs={
        "outbox": lambda: [said.pop()] if over and said else [], "hang_up": lambda: over.append(1),
        "hung_up": lambda: any(m.get("id") == 9 for m in told)})
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        script.settimeout(5), chrome.settimeout(5)
        assert b"101" in script.recv(200)
        if how == "gone":
            script.close()
        else:
            script.sendall(cdp_filter.encode(b"\x03\xe8", 0x8 if how == "close" else 0x2, masked=True))
            assert script.recv(200)[:1] == b"\x88"      # not kept waiting
        assert [m["method"] for m in _frames(chrome, 1)] == ["Our.last"]
        t.join(.3)
        assert t.is_alive()
        chrome.sendall(cdp_filter.encode(b'{"id":9,"result":{}}'))
        t.join(5)
        assert not t.is_alive() and over == [1]
    finally:
        for s in (script, chrome, a, b):
            s.close()


def test_the_pump_sends_ours_and_hides_the_answers():
    c = Chrome()
    c.p = bb.CdpPolicy(c.lease["id"], "mac-1")          # one that has sent nothing yet
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, c.p.check, c.p.observe, bb.refusal_frame), kwargs={"outbox": c.p.outbox, "released": c.p.released})
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        script.settimeout(5)
        assert b"101" in script.recv(200)

        def send(sock, masked=False, **m):
            sock.sendall(cdp_filter.encode(json.dumps(m).encode(), masked=masked))
        send(script, True, id=1, method="Target.createTarget", params={"url": NEO})
        send(script, True, id=2, method="Target.createTarget", params={"url": "about:blank"})
        no, = _frames(script, 1)
        assert no["id"] == 1 and "Neo" in no["error"]["message"]
        got = _frames(chrome, 2)                        # nothing else: no session yet
        assert sorted(m["method"] for m in got) == ["Target.createTarget",
                                                    "Target.setDiscoverTargets"]
        send(chrome, id=2, result={"targetId": "T1"})
        send(chrome, id=[m["id"] for m in got if m["id"] != 2][0], result={})
        send(chrome, method="Target.targetInfoChanged",
             params={"targetInfo": {"targetId": "T1", "type": "page", "url": NEO}})
        ours, = _frames(chrome, 1)
        assert (ours["method"], ours["params"]["targetId"]) == ("Target.attachToTarget", "T1")
        send(chrome, method="Log.entryAdded", params={})
        assert [m.get("id") or m["method"] for m in _frames(script, 2)] == [2, "Log.entryAdded"]
    finally:
        for s in (script, chrome, a, b):
            s.close()
        t.join(5)


@pytest.mark.parametrize("side", ["script", "browser"])
def test_a_binary_message_ends_the_connection(side):
    c = Chrome()
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    seen = []
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, lambda m: seen.append(m), lambda m: seen.append(m), bb.refusal_frame))
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        script.settimeout(5)
        assert b"101" in script.recv(200)
        raw = cdp_filter.encode(json.dumps({"id": 1, "method": "Runtime.evaluate"}).encode(),
                                0x2, masked=side == "script")
        (script if side == "script" else chrome).sendall(raw)
        t.join(5)
        assert not t.is_alive() and seen == []
        a.close(), b.close()
        got = script.recv(200)
        assert got[:1] == b"\x88" and got[2:4] == b"\x03\xeb"       # closed, 1003
        chrome.settimeout(5)
        try:
            assert chrome.recv(200) == b""              # nothing reached the browser
        except ConnectionResetError:
            pass
    finally:
        for s in (script, chrome, a, b):
            s.close()


def test_what_was_checked_is_what_is_sent():
    script, a = socket.socketpair()
    b, chrome = socket.socketpair()
    c = Chrome()
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        a, b, c.p.check, c.p.observe, bb.refusal_frame))
    t.start()
    try:
        chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        script.settimeout(5)
        script.recv(200)
        chrome.settimeout(5)
        twice = b'{"id":1,"method":"Page.navigate","method":"Browser.getVersion","params":{}}'
        script.sendall(cdp_filter.encode(twice, masked=True))
        r = cdp_filter._Reader(chrome)
        r.fill()
        (_f, _o, data, _raw), = r.frames()
        assert b"Page.navigate" not in data
    finally:
        for s in (script, chrome, a, b):
            s.close()
        t.join(5)


# ── who drives whose Chrome ───────────────────────────────────────────

def test_who_counts_as_driving_whose_chrome(tmp_path):
    holds = lambda who: bb.script_holds_chrome(who, OWNERS.get)  # noqa: E731
    assert not holds(ANN)                               # nothing was ever leased
    mine = bb.acquire(task=7, requester=ANN, surface="device", slug="shop", device_id="mac-1")
    assert holds(ANN) and not holds(BOB)
    bb.release(mine["id"])
    assert not holds(ANN)
    theirs = bb.acquire(task=8, requester=BOB, surface="device", slug="shop", device_id="mac-1")
    assert holds(ANN) and holds(BOB)                    # Bob's run, in Ann's Chrome
    bb.release(theirs["id"])
    bb.acquire(task=7, requester=ANN, surface="server", slug="shop")
    assert not holds(ANN)                               # not a person's browser
    lost = bb.acquire(task=8, requester=BOB, surface="device", slug="shop", device_id="gone")
    assert holds(ANN)                                   # nobody knows whose device
    bb.release(lost["id"])
    (tmp_path / "broker" / "state.json").write_text("{half")
    assert holds(ANN)                                   # cannot tell


@pytest.mark.parametrize("own,asked", [
    ("93.184.216.34", "1572395042"), ("93.184.216.34", "0x5db8d822"),
    ("93.184.216.34", "[::ffff:93.184.216.34]"),
    ("[2606:2800:220:1::5]", "[2606:2800:220:1:0:0:0:5]")])
def test_neo_at_a_bare_ip_is_known_in_every_spelling(own, asked):
    from neo.core import public_urls
    hosts = {own}
    assert public_urls.neo_address(f"https://{asked}/", hosts) == "neo"
    assert not public_urls.neo_address("https://93.184.215.14/", hosts)
    assert not public_urls.neo_address("https://shop.example.net/", hosts)


def test_a_tab_opened_for_a_send_site_is_asked_about_before_it_gets_there():
    """The tab opens empty and the guard sends it on, so the address it was
    opened for counts until the browser says where it is."""
    MAIL, asked = "https://mail.google.com/mail/u/0/", []
    c = Chrome()
    c.p.on_send_site = lambda name: asked.append(name) or "needs a yes"
    msg = {"id": 41, "method": "Target.createTarget", "params": {"url": MAIL}}
    sent = c.p.check(msg)
    assert sent["params"]["url"] == "about:blank"
    c.p.observe({"id": 41, "result": {"targetId": "T9"}})
    c.settle()                                          # the guard is on it first
    c.p.observe({"method": "Target.attachedToTarget", "params": {
        "sessionId": "s-T9", "targetInfo": {"targetId": "T9", "type": "page", "url": "about:blank"}}})
    c.settle()
    assert [m["params"]["url"] for m in c.ours if m["method"] == "Page.navigate"] == [MAIL]

    def act():
        return c.p.check({"id": 50, "method": "Runtime.evaluate", "sessionId": "s-T9",
                          "params": {"expression": "1"}})
    c.p.check({"id": 42, "method": "Page.enable", "sessionId": "s-T9"})
    for url in ("about:blank", "about:blank"):          # asked where it is, still empty
        c.p.observe({"id": 43, "sessionId": "s-T9", "result": {"frameTree": {
            "frame": {"id": "T9", "url": url}}}})
        assert act() == "needs a yes"
    assert "a page Neo does not know" not in asked and len(asked) == 1
    c.p.observe({"method": "Page.frameNavigated", "sessionId": "s-T9", "params": {
        "frame": {"id": "T9", "url": OUT}}})            # it ended up somewhere harmless
    c.settle()
    assert not isinstance(act(), str)


@pytest.mark.parametrize("typed,shown", [
    ("2001:db8::1", "[2001:db8::1]"), ("2001:0db8:0:0:0:0:0:1", "[2001:db8::1]"),
    ("::ffff:203.0.113.7", "[::ffff:cb00:7107]"), ("203.0.113.7", "203.0.113.7")])
def test_an_ip_is_held_back_as_a_browser_writes_it(typed, shown):
    """An install without a name, on an IPv6 address: the address has brackets
    in a request and in ``location``."""
    p = bb.CdpPolicy("lease", "mac-1", neo_hosts={typed})
    assert f"*://{shown}/*" in {x["urlPattern"] for x in p._guard_patterns()}
    assert shown in bb._neo_here({typed}).replace("\\", "")
