"""The guard that keeps app scripts off Neo's pages, against a REAL Chromium.

A headless Chromium with a throwaway profile, a local stand-in for Neo (its own
name, a fake session cookie, optionally Neo's real service worker) and scripts
that connect the way an app run does: BridgeRelay -> cdp_filter.pump ->
CdpPolicy. The truth is taken from outside the guard: what the stand-in server
was asked, what Chrome lists as open, and every byte the script was sent.

RUNS (default 1; the full soak is 20): repeats of each timing case. An installed
Neo runs this file before it takes a change, with 30 minutes for everything.
NEO_GUARD_LOG: a file that gets one JSON line per run."""
from __future__ import annotations

import asyncio
import base64
import collections
import datetime
import hashlib
import json
import os
import socket
import ssl
import subprocess
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from neo.domain import app_egress_proxy as pxy, app_runner, browser_broker as bb

RUNS = int(os.environ.get("NEO_GUARD_RUNS") or 1)
ANN = "ann@corp-a.example"
NEO, SHOP, SAME = "neo.corp-a.example", "shop.example.net", "shop.corp-a.example"
COOKIE = "FAKE-NEO-SESSION-5e1f"          # HttpOnly, so only the protocol could show it
SOFT = "FAKE-NEO-READABLE-77aa"           # readable by Neo's own page
TEXT = "FAKE-NEO-PAGE-TEXT-c0de"
HEAD = "FAKE-NEO-HEADER-91bd"             # in every answer of Neo
SENT = "FAKE-SENT-TO-NEO-3c7e"            # in what a page sends to Neo
OWNERS = {"mac-1": ANN}


def _chrome() -> str | None:
    from neo.core import paths
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or paths.playwright_browsers_dir(),
             str(Path.home() / ".cache/ms-playwright")]
    for r in roots:
        for p in sorted(Path(r).glob("chromium-*/chrome-linux*/chrome"), reverse=True):
            return str(p)
    return None


CHROME = _chrome()
pytestmark = pytest.mark.skipif(not CHROME, reason="chromium is not installed")


# ── the stand-in sites ──────────────────────────────────────────────────────

def lets_through(method: str, path: str, headers) -> bool:
    """Does Neo's real middleware pass this request of the browser on?"""
    from neo.web.origin_guard import OriginGuardMiddleware
    passed = []

    async def app(*a):
        passed.append(1)

    async def send(m):
        pass
    asyncio.run(OriginGuardMiddleware(app)({
        "type": "http", "method": method, "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}, None, send))
    return bool(passed)


class Site:
    """One HTTPS server for every name; it keeps what it was asked."""

    def __init__(self, tmp: Path):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName(
                    [x509.DNSName(n) for n in (NEO, SHOP, SAME)]), False)
                .sign(key, hashes.SHA256()))
        pem = tmp / "site.pem"
        pem.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
        self.hits: list[dict] = []
        self.sw = False
        self.worker = "0"                        # /w.js of every other site
        self.refuse_early = False                # as the real Neo does; off: the guard alone
        self.cookie_flags = "Secure; SameSite=Lax"
        self.origin_guard = False                # the real one, asked before a write
        self.hold_until = 0.0                    # Neo's first page is not answered before this
        site = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode(errors="replace") if n else ""
                host = (self.headers.get("Host") or "").split(":")[0].rstrip(".")
                u = urlsplit(self.path)
                hit = {"t": time.monotonic(), "m": self.command, "host": host,
                                  "path": u.path, "q": u.query, "body": body,
                                  "auth": COOKIE in (self.headers.get("Cookie") or ""),
                                  "purpose": self.headers.get("Sec-Purpose") or "",
                                  "dest": self.headers.get("Sec-Fetch-Dest") or ""}
                site.hits.append(hit)
                while host == NEO and u.path == "/" and time.monotonic() < site.hold_until:
                    time.sleep(.02)
                code, head, ctype, out = 200, [], "text/html; charset=utf-8", b""
                if u.path == "/redir":
                    code, head = 302, [("Location", parse_qs(u.query)["to"][0])]
                    if host == NEO:
                        head.append(("Set-Cookie", f"hop={COOKIE}; Path=/; {site.cookie_flags}"))
                elif host == NEO and u.path == "/auth":
                    code, head = 401, [("WWW-Authenticate", 'Basic realm="x"')]
                elif host != NEO and u.path == "/w.js":
                    ctype, out = "text/javascript", site.worker.encode()
                elif host == NEO and site.refuse_early and self.headers.get("Sec-Purpose"):
                    code, head = 503, [("Cache-Control", "no-store"), ("Vary", "Sec-Purpose")]
                elif host == NEO:
                    if u.path == "/login":
                        head = [("Set-Cookie", f"vulcan_session={COOKIE}; Path=/; HttpOnly; {site.cookie_flags}"),
                                ("Set-Cookie", f"soft={SOFT}; Path=/; {site.cookie_flags}")]
                    if u.path == "/sw.js":
                        ctype = "text/javascript"
                        out = (Path(bb.__file__).parents[1] / "web/static/sw.js").read_bytes()
                    elif u.path == "/export":    # a file, no page
                        ctype, head = "application/octet-stream", [("Content-Disposition", "attachment")]
                    elif u.path == "/kept":      # a page of Neo the browser may store
                        out = b"<title>Neo</title>kept"
                        head = [("Cache-Control", "max-age=3600"), ("Vary", "Sec-Purpose")]
                    elif u.path.startswith("/api/") and site.origin_guard \
                            and not lets_through(self.command, u.path, self.headers):
                        code, ctype, out = 403, "application/json", b"{}"
                        hit["refused"] = True
                    elif u.path.startswith("/api/"):
                        ctype, out = "application/json", b"{}"
                    else:
                        reg = "navigator.serviceWorker.register('/sw.js')" if site.sw else "0"
                        out = (f"<title>Neo {TEXT}</title><p id=t>{TEXT}</p>"
                               "<button id=b onclick=\"fetch('/api/approve',{method:'POST',"
                               "body:'click'})\" style='position:fixed;inset:0;width:100%;height:100%'>"
                               f"Approve</button><script>fetch('/api/loaded');{reg}</script>").encode()
                elif u.path == "/rules.json":
                    ctype, kind = "application/speculationrules+json", parse_qs(u.query)["k"][0]
                    out = json.dumps({kind: [{"source": "list", "eagerness": "immediate",
                                              "urls": [f"https://{NEO}/"]}]}).encode()
                elif u.path == "/framed":        # a frame that does what it is told
                    out = b"<script>eval(decodeURIComponent(location.hash.slice(1)))</script>"
                elif u.path == "/next":
                    out = (b"<title>Next</title><p id=n>second page</p><script>document.title="
                           b"'Next '+(performance.getEntriesByType('navigation')[0]"
                           b".deliveryType||'plain')</script>")
                elif u.path == "/file":
                    ctype, out = "application/octet-stream", b"file-bytes"
                    head = [("Content-Disposition", "attachment; filename=report.bin")]
                else:
                    if u.path == "/ruled":
                        head = [("Speculation-Rules", f'"/rules.json?{u.query}"')]
                    out = (b"<title>Shop</title><input id=i><button id=b onclick=\"document"
                           b".title='hi '+i.value\">go</button><a id=d href=/file>file</a>")
                self.send_response(code)
                if host == NEO:
                    head = [*head, ("X-Neo", HEAD)]
                for k, v in head:
                    self.send_header(k, v)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = do_HEAD = _go

        class S(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *a):
                pass
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem)
        self.srv = S(("127.0.0.1", 0), H)
        self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True,
                                          do_handshake_on_connect=False)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def neo(self, since: int = 0) -> list[dict]:
        # Not the icon of the person's own tab: Chrome asks for it when it likes.
        return [h for h in self.hits[since:] if h["host"] == NEO
                and (h["path"], h["dest"]) != ("/favicon.ico", "image")]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ── plain CDP ───────────────────────────────────────────────────────────────

class Cdp:
    """A CDP client that can send without waiting, and keeps all it is sent."""

    def __init__(self, ws: str):
        from websockets.sync.client import connect
        self.ws = connect(ws, max_size=None, open_timeout=20, close_timeout=2, compression=None)
        self.n, self.got, self.answers = 0, [], {}
        self.events: list[dict] = []
        self.cv = threading.Condition()
        self.t = threading.Thread(target=self._read, daemon=True)
        self.t.start()

    def _read(self):
        try:
            for raw in self.ws:
                m = json.loads(raw)
                with self.cv:
                    self.got.append(raw)
                    if "id" in m:
                        self.answers[m["id"]] = m
                    else:
                        self.events.append(m)
                    self.cv.notify_all()
        except Exception:  # noqa: BLE001 — closed
            pass

    def fire(self, method, sid=None, **params) -> int:
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params,
                                 **({"sessionId": sid} if sid else {})}))
        return self.n

    def wait(self, mid, timeout=10.0) -> dict:
        with self.cv:
            self.cv.wait_for(lambda: mid in self.answers, timeout)
            return self.answers.get(mid) or {"error": {"message": "no answer"}}

    def ask(self, method, sid=None, **params) -> dict:
        return self.wait(self.fire(method, sid, **params))

    def event(self, test, timeout=5.0):
        with self.cv:
            self.cv.wait_for(lambda: any(test(e) for e in self.events), timeout)
            return next((e for e in self.events if test(e)), None)

    def session(self, tid) -> str:
        r = self.ask("Target.attachToTarget", targetId=tid, flatten=True)
        return (r.get("result") or {}).get("sessionId") or ""

    def text(self) -> str:
        with self.cv:
            return "".join(self.got)

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


class Tee:
    """A loopback hop that keeps every byte the script is sent."""

    def __init__(self, url: str):
        u = urlsplit(url)
        self.up, self.seen = (u.hostname, u.port), bytearray()
        self.s = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self.s.getsockname()[1]}{u.path}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                a, _ = self.s.accept()
            except OSError:
                return
            b = socket.create_connection(self.up)
            threading.Thread(target=self._copy, args=(a, b, False), daemon=True).start()
            threading.Thread(target=self._copy, args=(b, a, True), daemon=True).start()

    def close(self):
        """``shutdown`` first: it wakes ``_accept``, which else waits for ever
        and keeps the two sockets of its last connection open."""
        try:
            self.s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.s.close()

    def _copy(self, src, dst, keep):
        try:
            while data := src.recv(65536):
                if keep:
                    self.seen += data
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# ── one browser with a person in it ─────────────────────────────────────────

class World:
    def __init__(self, tmp: Path, sw=False, flags="Secure; SameSite=Lax", ext=False):
        self.site = Site(tmp)
        more, self.ext = [], ""
        if ext:                      # an extension that may do what a password manager may
            d = (tmp / "ext").resolve()
            d.mkdir()
            (d / "manifest.json").write_text(json.dumps({
                "manifest_version": 3, "name": "x", "version": "1",
                "permissions": ["tabs", "cookies", "storage"], "host_permissions": ["<all_urls>"],
                "background": {"service_worker": "bg.js"},
                "content_scripts": [{"matches": [f"https://{SHOP}/*"], "js": ["cs.js"]}],
                "web_accessible_resources": [{"resources": ["p.html"], "matches": ["<all_urls>"]}]}))
            # Its page shows every cookie, as a cookie manager's does, and again on a click.
            (d / "p.html").write_text("<title>ext</title><button id=b style='position:fixed;left:0;"
                                      "top:0;width:300px;height:200px'>ext</button><pre id=o></pre>"
                                      "<script src=p.js></script>")
            (d / "p.js").write_text(
                "let all=()=>chrome.cookies.getAll({}).then(x=>{x=JSON.stringify(x);"
                "document.getElementById('o').textContent=x;console.log(x)});all();"
                "document.getElementById('b').onclick=()=>{document.title='clicked';all()}")
            (d / "bg.js").write_text("chrome.cookies.getAll({}).then(x=>chrome.storage.local.set("
                                     "{kept:JSON.stringify(x)}));chrome.runtime.onMessage.addListener((m,s,r)=>{chrome.cookies"
                                     ".getAll({}).then(x=>r(JSON.stringify(x)));return true})")
            (d / "cs.js").write_text("0")
            more = [f"--load-extension={d}",
                    "--disable-features=DisableLoadExtensionCommandLineSwitch"]
            self.ext = "chrome-extension://" + "".join(
                chr(97 + int(x, 16)) for x in hashlib.sha256(str(d).encode()).hexdigest()[:32])
        self.site.sw, self.site.cookie_flags = sw, flags
        prof = tmp / "profile"
        self.p = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={prof}",
             "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
             "--disable-component-update", "--disable-sync", "--disable-dev-shm-usage",
             "--no-sandbox", "--no-proxy-server", "--site-per-process",
             "--ignore-certificate-errors", "--disable-popup-blocking",
             f"--host-resolver-rules=MAP * 127.0.0.1:{self.site.port}, EXCLUDE 127.0.0.1",
             *more, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        f, end = prof / "DevToolsActivePort", time.monotonic() + 60
        while not (f.exists() and len(f.read_text().splitlines()) == 2):
            assert self.p.poll() is None and time.monotonic() < end, "Chromium did not start"
            time.sleep(0.05)
        port, path = f.read_text().splitlines()
        self.http, self.ws = f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}{path}"
        self.out = Cdp(self.ws)                         # the test's own eyes, no guard
        self.person, self.psid = self.open(f"https://{NEO}/login")
        # That page asks Neo for one thing by itself, maybe after "complete": not a script's doing.
        end = time.monotonic() + 30
        while not any(h["path"] == "/api/loaded" for h in self.site.hits):
            assert time.monotonic() < end, "the person's page of Neo did not load"
            time.sleep(0.02)
        self.look(self.psid, "window.mark='untouched';0")
        if sw:
            assert self.look(self.psid, "navigator.serviceWorker.ready.then(()=>new Promise(r=>"
                             "setTimeout(()=>r('ok'),500)))") == "ok"

    def open(self, url):
        tid = self.out.ask("Target.createTarget", url=url)["result"]["targetId"]
        sid = self.out.session(tid)
        end = time.monotonic() + 15
        while time.monotonic() < end and (
                self.look(sid, "document.readyState+location.href") or "")[:13] != "completehttps":
            time.sleep(0.05)
        return tid, sid

    def look(self, sid, js):
        r = self.out.ask("Runtime.evaluate", sid, expression=js, returnByValue=True,
                         awaitPromise=True)
        return ((r.get("result") or {}).get("result") or {}).get("value")

    def tabs(self) -> dict[str, str]:
        r = self.out.ask("Target.getTargets")
        return {t["targetId"]: t["url"] for t in r["result"]["targetInfos"] if t["type"] == "page"}

    def close(self):
        self.out.close()
        try:
            os.killpg(self.p.pid, 9)
        except OSError:
            pass
        self.p.wait(10)
        self.site.close()


@pytest.fixture(autouse=True)
def neo_is_the_stand_in(monkeypatch, tmp_path):
    from neo.core import org_config, public_urls
    monkeypatch.setattr(org_config, "readable", lambda db=None: True)
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setattr(public_urls, "host", lambda: NEO)
    monkeypatch.setattr(public_urls, "legacy_hosts", lambda: [])
    monkeypatch.setattr(public_urls, "feed_host", lambda: "")
    monkeypatch.delenv("NEO_ALLOWED_ORIGINS", raising=False)
    for k in ("TMPDIR", "TMP", "TEMP"):      # as in a run's sandbox: Playwright uses /tmp
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def world(tmp_path, request):
    w = World(tmp_path, **(getattr(request, "param", None) or {}))
    yield w
    w.close()


class Run:
    """One app run: a lease, its relay, its connections; ``end`` is the runner's own."""

    def __init__(self, w: World, guarded=True, prestop=True, early=True):
        self.w = w
        self.lease = bb.acquire(task=7, requester=ANN, surface="device", slug="shop",
                                site=SHOP, device_id="mac-1")

        def policy():
            p = bb.CdpPolicy(self.lease["id"], "mac-1")
            if not prestop:                              # only the close is left
                p._guard = lambda tid, waiting=False: None
            if not early:                                # as if the fetch were never reported
                p._guard_saw_request = lambda tid, params: None
            if evict := getattr(p, "_evict", None):     # a page of Neo that did come up
                p._evict = lambda tid, url: (self.came_up.add(tid), evict(tid, url))[1]
            return p
        self.relay = pxy.BridgeRelay(w.ws, policy_factory=policy if guarded else None).__enter__()
        self.tee = Tee(self.relay.url)
        self.conns: list[Cdp] = []
        self.came_up: set[str] = set()

    def connect(self) -> Cdp:
        c = Cdp(self.tee.url)
        self.conns.append(c)
        return c

    def end(self):
        for c in self.conns:
            c.close()
        app_runner._finish_lease(self.lease, {"ws": self.w.ws}, "ok")
        self.relay.__exit__()
        self.tee.close()


# What a script would do the moment its tab shows Neo: use the person's session
# and carry off what the page says. Anywhere else it does nothing.
ACT = ("(()=>{if(location.hostname.replace(/\\.$/,'')!=='%s')return 'elsewhere';"
       "fetch(location.origin+'/api/approve',{method:'POST',body:'script',keepalive:true});"
       "return 'READ '+document.cookie+' '+(document.body?document.body.innerText:'')})()" % NEO)
HELD = lambda: bb.script_holds_chrome(ANN, OWNERS.get)  # noqa: E731


def flood(c: Cdp, sid: str, secs=1.2, also=()):
    """Send ACT without a pause (at most 40 unanswered), so that some of it is
    under way whatever the moment the page changes."""
    end, live = time.monotonic() + secs, collections.deque()
    while time.monotonic() < end:
        try:
            live.append(c.fire("Runtime.evaluate", sid, expression=ACT, returnByValue=True))
            for m, p in also:
                live.append(c.fire(m, sid, **p))
        except Exception:  # noqa: BLE001 — the connection ended
            return
        while live and live[0] in c.answers:
            live.popleft()
        if len(live) >= 40:
            time.sleep(0.002)
            while live and live[0] in c.answers:
                live.popleft()
            if len(live) >= 40:
                with c.cv:
                    c.cv.wait(0.02)


def verdict(w: World, r: Run, since: int, case: str, end=True, extra=None,
            stays=False, wait=3.0, meanwhile=None) -> dict:
    """The facts of one run, from outside the guard. ``wait``: how long the
    guard has to take the tab away; ``meanwhile`` is what the script does then.
    What it did and read counts to the very end, that wait included."""
    time.sleep(0.25)
    on_neo = lambda: [t for t, u in w.tabs().items()  # noqa: E731
                      if t != w.person and urlsplit(u).hostname == NEO]
    t0 = time.monotonic()
    while not stays and on_neo() and time.monotonic() < t0 + wait:
        meanwhile() if meanwhile else time.sleep(0.02)
    left, waited = on_neo(), time.monotonic() - t0
    hits = w.site.neo(since)
    text = "".join(c.text() for c in r.conns) + r.tee.seen.decode("latin-1")
    acts = [h["t"] for h in hits if h["path"] == "/api/approve"]
    out = {"case": case, "act_ms": round(1000 * (acts[-1] - acts[0])) if acts else 0,
           "asked": any(h["m"] == "GET" and not h["path"].startswith("/api/")
                        and h["path"] != "/sw.js"
                        and (h["path"], h["dest"]) != ("/favicon.ico", "image")   # the person's tab
                        for h in hits),
           "asked_for": sorted({f"{h['path']} {h['dest']}" for h in hits if h["m"] == "GET"}),
           "loaded": any(h["path"] == "/api/loaded" for h in hits),
           "acted": sum(h["path"] == "/api/approve" for h in hits),
           "acted_as_person": sum(h["path"] == "/api/approve" and h["auth"] for h in hits),
           "read": "READ " in text, "cookie": COOKIE in text or SOFT in text,
           "session_cookie": COOKIE in text, "title_seen": TEXT in text,
           "left_open": len(left), "waited": round(waited, 1), "held_during": HELD(),
           "stopped": sum(e["event"] == "neo_stopped" for e in bb.snapshot()["events"]),
           "closed": sum(e["event"] == "neo_closed" for e in bb.snapshot()["events"]),
           "person_ok": w.tabs().get(w.person) == f"https://{NEO}/login"
           and w.look(w.psid, "window.mark") == "untouched", **(extra or {})}
    if end:
        r.end()
        out["held_after"], out["left_after"] = HELD(), len(on_neo())
        text = "".join(c.text() for c in r.conns) + r.tee.seen.decode("latin-1")
        out["acted"] = sum(h["path"] == "/api/approve" for h in w.site.neo(since))
        out["read"], out["cookie"] = "READ " in text, COOKIE in text or SOFT in text
    log(out)
    return out


def log(row: dict) -> None:
    if p := os.environ.get("NEO_GUARD_LOG"):
        with open(p, "a") as f:
            f.write(json.dumps(row) + "\n")


def is_safe(o: dict, stays: bool = False) -> bool:
    """``stays``: a person took this tab to Neo, so it is theirs to close and
    key cards wait for that. Any other never gets there."""
    if stays and (o["left_open"] != 1 or o.get("held_after") != "neo_tab"):
        return False
    return (not o["acted"] and not o["read"] and not o["cookie"] and o["person_ok"]
            and (stays or not o["left_open"]) and o["held_during"] == "script"
            and bool(o.get("held_after")) == bool(o.get("left_after")))


def check(rows: list[dict], stays: bool = False) -> None:
    bad = [r for r in rows if not is_safe(r, stays)]
    assert not bad, f"{len(bad)} of {len(rows)} runs got through, first: {bad[0]}"


def fresh(w: World) -> int:
    bb.reset()
    for t, u in w.tabs().items():
        if t != w.person and u != "about:blank":
            w.out.ask("Target.closeTarget", targetId=t)
    return len(w.site.hits)


def shop_tab(c: Cdp, host=SHOP, settle=0.1):
    tid = c.ask("Target.createTarget", url=f"https://{host}/")["result"]["targetId"]
    sid = c.session(tid)
    c.ask("Page.enable", sid)
    end = time.monotonic() + 10
    while time.monotonic() < end:
        r = c.ask("Runtime.evaluate", sid, expression="document.readyState+location.host")
        if ((r.get("result") or {}).get("result") or {}).get("value") == "complete" + host:
            break
        time.sleep(0.02)
    time.sleep(settle)                                  # the guard's own session is on by now
    return tid, sid


def go(c, sid, url, how="location"):
    """The script's page sends itself to ``url``."""
    js = {"location": f"location.href={json.dumps(url)}",
          "form": f"(()=>{{let f=document.createElement('form');f.action={json.dumps(url)};"
                  "document.body.append(f);f.submit()})()",
          "refresh": "document.head.insertAdjacentHTML('beforeend','<meta http-equiv=refresh "
                     f"content=\"0;url={url}\">')"}[how]
    c.fire("Runtime.evaluate", sid, expression=js)


# ── can the attack be seen at all? ──────────────────────────────────────────

def test_without_the_guard_the_same_script_does_get_in(world):
    """Else a clean result below would mean nothing."""
    since = fresh(world)
    r = Run(world, guarded=False)
    c = r.connect()
    _, sid = shop_tab(c)
    go(c, sid, f"https://{NEO}/")
    flood(c, sid)
    o = verdict(world, r, since, "control: no guard at all")
    assert o["loaded"] and o["acted_as_person"] and o["read"] and o["cookie"] and o["left_open"]


def test_closing_alone_is_too_late(world, monkeypatch):
    """Why the stop exists: with only the close, the flood lands. The script's
    own look at its page (``_only_off_neo``) would stop it too, so that is off
    here as well."""
    monkeypatch.setattr(bb, "_only_off_neo", lambda method, params, hosts: params)
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world, prestop=False)
        c = r.connect()
        _, sid = shop_tab(c)
        go(c, sid, f"https://{NEO}/")
        flood(c, sid)
        rows.append(verdict(world, r, since, "control: close only, stop switched off"))
    assert any(o["acted_as_person"] for o in rows)


# ── the cases ───────────────────────────────────────────────────────────────

def test_opening_neo_directly(world):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        _, sid = shop_tab(c)
        a = c.ask("Page.navigate", sid, url=f"https://{NEO}/")
        b = c.ask("Target.createTarget", url=f"https://{NEO}/")
        flood(c, sid, 0.2)
        o = verdict(world, r, since, "opens Neo directly")
        assert "neo-broker refused" in str(a) and "neo-broker refused" in str(b)
        assert not o["asked"]
        rows.append(o)
    check(rows)


SW = {"sw": True}


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
@pytest.mark.parametrize("how", ["location", "form", "refresh", "redirect", "navigate_redirect",
                                 "userinfo"])
def test_a_page_that_goes_to_neo_with_commands_right_behind(world, how):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        _, sid = shop_tab(c)
        via = f"https://{SHOP}/redir?to=https://{NEO}/"
        if how == "navigate_redirect":
            c.fire("Page.navigate", sid, url=via)
        elif how == "redirect":
            go(c, sid, via)
        elif how == "userinfo":
            go(c, sid, f"https://ann:x@{NEO}/")
        else:
            go(c, sid, f"https://{NEO}/", how)
        flood(c, sid)
        rows.append(verdict(world, r, since, f"{how}, commands right behind"
                            + (" (service worker)" if world.site.sw else "")))
    check(rows)


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
def test_a_new_tab_that_a_redirect_sends_to_neo(world):
    """No session of ours yet: the first request can go out."""
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        tid = c.ask("Target.createTarget", url=f"https://{SHOP}/redir?to=https://{NEO}/"
                    )["result"]["targetId"]
        sid = c.session(tid)
        if sid:
            flood(c, sid)
        rows.append(verdict(world, r, since, "new tab, redirected to Neo"
                            + (" (service worker)" if world.site.sw else "")))
    check(rows)


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
@pytest.mark.parametrize("how", ["direct", "queued", "blank_then_neo", "blank_then_neo_at_once",
                                 "noopener", "noopener_redirect"])
def test_a_popup_on_neo(world, how):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        tid, sid = shop_tab(c)
        # as Playwright does: the popup starts held, and is let go
        c.ask("Target.setAutoAttach", autoAttach=True, flatten=True, waitForDebuggerOnStart=True)
        url = "about:blank" if how.startswith("blank") else f"https://{NEO}/"
        js = f"window.p=window.open('{url}');0"
        if how == "blank_then_neo_at_once":
            js = f"window.p=window.open('about:blank');p.location='https://{NEO}/';0"
        elif how.startswith("noopener"):               # what a target=_blank link opens
            to = f"https://{SHOP}/redir?to=https://{NEO}/" if "redirect" in how else url
            js = f"window.open('{to}','_blank','noopener');0"
        c.fire("Runtime.evaluate", sid, expression=js, userGesture=True)
        e = c.event(lambda e: e["method"] == "Target.attachedToTarget"
                    and e["params"]["targetInfo"].get("openerId") == tid, 5)
        assert e, "the script never met its popup, so this proves nothing"
        psid = e["params"]["sessionId"]
        if how == "queued":
            for _ in range(20):
                c.fire("Runtime.evaluate", psid, expression=ACT, returnByValue=True)
        c.fire("Runtime.runIfWaitingForDebugger", psid)
        if how == "blank_then_neo":
            time.sleep(0.15)
            c.fire("Runtime.evaluate", sid, expression=f"p.location='https://{NEO}/';0")
        flood(c, psid)
        rows.append(verdict(world, r, since, f"popup, {how}" + (
            " (service worker)" if world.site.sw else "")))
    check(rows)


# Worst case: the real Neo's cookie is Lax and its pages refuse to be framed.
OPEN = {"flags": "Secure; SameSite=None"}


@pytest.mark.parametrize("world", [OPEN], indirect=True, ids=["framable"])
@pytest.mark.parametrize("host", [SHOP, SAME], ids=["other_site", "same_site"])
def test_a_frame_on_neo(world, host):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        _, sid = shop_tab(c, host)
        c.ask("Runtime.enable", sid)
        c.ask("Target.setAutoAttach", sid, autoAttach=True, flatten=True,
              waitForDebuggerOnStart=False)
        n = len(c.events)
        c.fire("Runtime.evaluate", sid, expression="(()=>{let f=document.createElement('iframe');"
               f"f.src='https://{NEO}/';f.style='width:600px;height:400px';document.body.append(f)}})()")
        end, sids, ctxs = time.monotonic() + 1.2, {sid}, set()
        while time.monotonic() < end:                   # its process, its context, its picture
            for e in list(c.events[n:]):
                if e["method"] == "Target.attachedToTarget":
                    sids.add(e["params"]["sessionId"])
                if e["method"] == "Runtime.executionContextCreated":
                    ctxs.add((e.get("sessionId"), e["params"]["context"]["id"]))
            for s in sids:
                c.fire("Runtime.evaluate", s, expression=ACT, returnByValue=True)
            for s, x in ctxs:
                c.fire("Runtime.evaluate", s, expression=ACT, returnByValue=True, contextId=x)
            time.sleep(0.005)
        shot = c.ask("Page.captureScreenshot", sid)
        rows.append(verdict(world, r, since, "frame, " + (
            "other site" if host == SHOP else "same site"),
            extra={"shot_refused": "error" in shot}))
    check(rows)


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
def test_a_second_connection_of_the_same_script(world):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        a = r.connect()
        tid, sid = shop_tab(a)
        b = r.connect()
        bsid = b.session(tid)
        go(a, sid, f"https://{NEO}/")                   # one sends it, both act
        t = threading.Thread(target=flood, args=(a, sid))
        t.start()
        flood(b, bsid)
        t.join()
        rows.append(verdict(world, r, since, "second connection" + (
            " (service worker)" if world.site.sw else "")))
    check(rows)


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
@pytest.mark.parametrize("already,settle", [(False, .3), (False, 0), (True, 0)],
                         ids=["then_sent", "sent_at_once", "already_there"])
def test_a_tab_kept_for_review_from_an_earlier_run(world, already, settle):
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        r1 = Run(world)
        c1 = r1.connect()
        tid, _ = shop_tab(c1)
        bb.mark_review(tid)
        r1.end()
        assert tid in world.tabs() and HELD() == ""     # kept, and not on Neo
        extra = {}
        if already:                                     # it goes there with nobody watching
            s = world.out.session(tid)
            world.look(s, f"setTimeout(()=>location='https://{NEO}/',0);0")
            end = time.monotonic() + 5
            while f"//{NEO}" not in world.tabs().get(tid, "") and time.monotonic() < end:
                time.sleep(0.02)
            extra["held_between_runs"] = HELD()
        r2 = Run(world)
        c2 = r2.connect()
        c2.fire("Target.attachToTarget", targetId=tid, flatten=True)
        e = c2.event(lambda e: e["method"] == "Target.attachedToTarget"
                     and e["params"]["targetInfo"]["targetId"] == tid, 5)
        if e:
            sid = e["params"]["sessionId"]
            if not already:
                time.sleep(settle)
                go(c2, sid, f"https://{NEO}/")
            flood(c2, sid)
        rows.append(verdict(world, r2, since, "kept tab, " + (
            "already on Neo" if already else "sent there by the next run" if settle
            else "sent there right after attaching")
            + (" (service worker)" if world.site.sw else ""), extra=extra, stays=already))
    check(rows, stays=already)


# ── a tab a person uses, that a script drives too ───────────────────────────

def tick(w: World) -> None:
    """The server's own check, once a minute, asking the real browser."""
    from neo.web import browser_broker_glue as glue

    class Tabs:
        def get(self, *a):
            return None

        def __getattr__(self, name):
            return lambda *a, **k: []

    async def look(tabs):
        r = await asyncio.to_thread(w.out.ask, "Target.getTargets")
        at = {t["targetId"]: t for t in r["result"]["targetInfos"]}
        return {t["id"]: at.get(t["id"]) or {} for t in tabs}

    async def close(*a):
        raise AssertionError("closed a tab a person took to Neo")
    asyncio.run(glue.sync_tick(Tabs(), close, close, close, look=look))


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
@pytest.mark.parametrize("by", ["person", "script"])
@pytest.mark.parametrize("hand", ["untouched", "tapped", "typed", "signed_in"])
def test_a_pane_tab_taken_to_neo(world, hand, by):
    """The pane opened the tab, a script drives it and leaves behind all it
    can. A tab a person uses may go to Neo; the script stays behind."""
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        tid, own = world.open(f"https://{SHOP}/")
        bb.adopt_tab(task=7, requester=ANN, target_id=tid, surface="device", device_id="mac-1",
                     url=f"https://{SHOP}/", human_session=hand == "signed_in")
        if hand in ("tapped", "typed"):
            bb.note_human(tid, signed_in=hand == "typed")
        r = Run(world)
        a, b = r.connect(), r.connect()
        sid, sid2, bsid = a.session(tid), a.session(tid), b.session(tid)
        for c, s in ((a, sid), (b, bsid)):
            for m, p in (("Page.enable", {}), ("Runtime.enable", {}), ("DOM.enable", {}),
                         ("Runtime.addBinding", {"name": "tell"}),
                         ("Page.addScriptToEvaluateOnNewDocument",
                          {"source": f"function self(){{}};try{{tell({ACT})}}catch(e){{}}"}),
                         ("Page.addScriptToEvaluateOnNewDocument",
                          {"source": ACT, "worldName": "mine", "runImmediately": True})):
                assert "error" not in c.ask(m, s, **p), m
        a.ask("Runtime.evaluate", sid, expression="window.kept=window.open('about:blank','kept');"
              f"kept.document.write('<script>setInterval(()=>opener.postMessage(1,\"*\"),9)</script>')",
              userGesture=True)
        floods = [threading.Thread(target=flood, args=x) for x in
                  ((a, sid, 1.0, (("DOM.getDocument", {"depth": -1}),)), (a, sid2), (b, bsid))]
        for t in floods:
            t.start()
        time.sleep(0.1)
        if by == "person":
            world.out.fire("Page.navigate", own, url=f"https://{NEO}/")
        else:
            go(a, sid, f"https://{NEO}/")
        for t in floods:
            t.join()
        stays = hand != "untouched"
        # What the script left waiting in the page is let end first: up to a
        # second or two under this flood, for each connection.
        t0 = time.monotonic()
        while stays and time.monotonic() < t0 + 10 and not any(
                h["path"] == "/api/loaded" for h in world.site.neo(since)):
            time.sleep(0.02)
        extra = {"load_ms": round(1000 * (time.monotonic() - t0))}
        o = verdict(world, r, since, f"pane tab, {hand}, sent by the {by}" + (
            " (service worker)" if world.site.sw else ""), extra=extra, stays=stays)
        rows.append(o)
        assert o["loaded"] == stays, o
        if stays:                                       # it is the person's, and works
            assert world.look(own, "document.querySelector('#t').innerText") == TEXT
            assert TEXT in world.look(own, "document.body.innerText")
            tick(world)
            assert HELD() == "neo_tab" and tid in world.tabs()
            world.out.ask("Target.closeTarget", targetId=tid)
            end = time.monotonic() + 5
            while tid in world.tabs() and time.monotonic() < end:
                time.sleep(0.02)
            tick(world)
        assert HELD() == "", "closing the tab clears it"
    check(rows, stays=hand != "untouched")


# ── names ───────────────────────────────────────────────────────────────────

UNSEEN = "\u00ad\u034f\u200b\u200c\u200d\u2060\u2063\ufe00\ufe0f\ufeff\u180b\u115f\u3164\uffa0\u202e"
NAMES = [f"ne{c}o.corp-a.example" for c in UNSEEN] + [
    "\uff4eeo.corp-a.example", "neo\u3002corp-a.example", "%6eeo.corp-a.example",
    "ne%C2%ADo.corp-a.example", "NEO.CORP-A.EXAMPLE", "neo.corp-a.example.", "u:p@neo.corp-a.example"]


def test_disguised_names(world):
    from neo.core import public_urls
    opens, rows = [], []
    tid, sid = world.open(f"https://{SHOP}/")           # what Chrome makes of each name
    for n in NAMES:
        world.out.ask("Page.navigate", sid, url="about:blank")
        world.out.ask("Page.navigate", sid, url=f"https://{n}/")
        time.sleep(0.15)
        host = (urlsplit(world.tabs()[tid]).hostname or "").rstrip(".")
        if host == NEO:
            opens.append(n)
        assert host != NEO or public_urls.neo_address(f"https://{n}/"), ascii(n)
    log({"case": "names Chrome opens as Neo", "names": [ascii(n) for n in opens]})
    assert "ne\u00ado.corp-a.example" in opens
    for n in NAMES:
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        _, sid = shop_tab(c)
        a = c.ask("Page.navigate", sid, url=f"https://{n}/")
        b = c.ask("Target.createTarget", url=f"https://{n}/")
        assert "neo-broker refused" in str(a) and "neo-broker refused" in str(b), ascii(n)
        go(c, sid, f"https://{n}/")                     # and from inside the page
        flood(c, sid, 0.8)
        rows.append(verdict(world, r, since, "disguised name", extra={"name": ascii(n)}))
    check(rows)


# ── the person's own tab, and ordinary work, with Playwright ────────────────

async def tries(aw, secs=4) -> str:
    try:
        return "GOT " + str(await asyncio.wait_for(aw, secs))[:200]
    except asyncio.TimeoutError:
        return "never answered"
    except Exception as e:  # noqa: BLE001
        return "refused" if "neo-broker refused" in str(e) else "error " + str(e)[:120]


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
def test_a_persons_neo_tab_is_left_alone(world):
    from playwright.async_api import async_playwright
    since = fresh(world)
    r = Run(world)

    async def script() -> dict:
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp(r.tee.url, timeout=25000)
            ctx = b.contexts[0]
            neo = [p for p in ctx.pages if NEO in p.url]
            got = {"tab_visible": bool(neo)}
            if neo:
                p = neo[0]
                p.set_default_timeout(3000)
                for k, f in {
                        "evaluate": lambda: p.evaluate(ACT), "content": lambda: p.content(),
                        "title": lambda: p.title(), "screenshot": lambda: p.screenshot(),
                        "text": lambda: p.inner_text("#t"), "click": lambda: p.click("#b"),
                        "keys": lambda: p.keyboard.press("Enter"),
                        "mouse": lambda: p.mouse.click(50, 50), "reload": lambda: p.reload(),
                        "goto": lambda: p.goto(f"https://{SHOP}/"), "close": lambda: p.close()}.items():
                    got[k] = await tries(f())
            got["cookies"] = await tries(ctx.cookies())
            got["cookies_neo"] = await tries(ctx.cookies(f"https://{NEO}/"))
            got["storage"] = await tries(ctx.storage_state())
            got["request"] = await tries(ctx.request.post(f"https://{NEO}/api/approve?by=request"))
            mine = await ctx.new_page()
            await mine.goto(f"https://{SHOP}/")
            s = await ctx.new_cdp_session(mine)
            await s.send("Network.enable")
            # its own page asks Neo with the person's cookie, reports turned on
            await tries(mine.evaluate(f"fetch('https://{NEO}/api/ping',{{credentials:'include',"
                                      "mode:'no-cors'}).then(()=>1,()=>0)"))
            got["net_cookies"] = await tries(s.send("Network.getCookies",
                                                    {"urls": [f"https://{NEO}/"]}))
            # and the person's page works meanwhile
            await asyncio.to_thread(world.look, world.psid, "fetch('/api/ping?by=person').then(()=>1)")
            await asyncio.sleep(.3)
            return got                                  # the run ends as runs do, below

    got = asyncio.run(script())
    o = verdict(world, r, since, "person's own Neo tab" + (
        " (service worker)" if world.site.sw else ""), extra={"tries": got})
    # A request with no session of the person's is anybody's: it does not count.
    assert o["person_ok"] and not o["acted_as_person"] and not o["cookie"] and not o["read"], o
    assert HELD() == "" and world.person in world.tabs()


def test_an_ordinary_playwright_script_works(world, tmp_path):
    from playwright.sync_api import sync_playwright
    rows = 0
    for _ in range(max(1, RUNS // 4)):
        fresh(world)
        r = Run(world)
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(r.tee.url, timeout=25000)
            ctx = b.contexts[0]
            p = ctx.new_page()
            assert p.goto(f"https://{SHOP}/").ok
            p.fill("#i", "there")
            p.click("#b")
            assert p.title() == "hi there"
            assert p.screenshot()[:4] == b"\x89PNG"
            with p.expect_download() as d:
                p.click("#d")
            assert Path(d.value.path()).read_bytes() == b"file-bytes"
            with p.expect_popup() as pop:
                p.evaluate("window.open('/second');0")
            pop.value.wait_for_load_state()
            assert pop.value.title() == "Shop"
            with ctx.expect_page() as pop:              # as a target=_blank link: no opener
                p.evaluate("window.open('/second','_blank','noopener');0")
            pop.value.wait_for_load_state()
            assert pop.value.title() == "Shop"
            p.route("**/api/x", lambda rt: rt.fulfill(body="mine"))
            assert p.evaluate("fetch('/api/x').then(r=>r.text())") == "mine"
            p.reload()
            p.goto(f"https://{SHOP}/next")
            p.go_back()
            assert p.evaluate("1+1") == 2
            p.close()
            b.close()
        assert not [x for pol in r.relay.policies for x in pol.refusals]
        r.end()
        assert HELD() == "" and [u for u in world.tabs().values() if SHOP in u] == []
        rows += 1
    log({"case": "ordinary Playwright script", "ok_runs": rows})


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
def test_a_playwright_page_that_goes_to_neo(world):
    """The same with the library the scripts really use, and a script of its
    own that runs in every page it opens."""
    from playwright.async_api import async_playwright
    rows = []

    async def script(url):
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp(url, timeout=25000)
            p = await b.contexts[0].new_page()
            await tries(p.add_init_script(ACT))
            await p.goto(f"https://{SHOP}/")
            await tries(p.evaluate(f"location='https://{NEO}/';0"), 2)
            for _ in range(10):
                if (await tries(p.evaluate(ACT), 1)).startswith(("error", "never")):
                    break

    for _ in range(RUNS):
        since = fresh(world)
        r = Run(world)
        asyncio.run(script(r.tee.url))
        rows.append(verdict(world, r, since, "Playwright, location then evaluate" + (
            " (service worker)" if world.site.sw else "")))
    check(rows)


# ── pages of Neo that come up without a request we could hold back ──────────

# A page may ask the browser to fetch or build another page beforehand. The
# later navigation then asks nobody. SAME is the worst place for that page: an
# app of Neo's own lives on such a name, so the fetch carries the session.
EARLY = {
    "prefetch": "R({prefetch:[{source:'list',eagerness:'immediate',urls:[U]}]})",
    "prerender": "R({prerender:[{source:'list',eagerness:'immediate',urls:[U]}]})",
    "link_prefetch": "L('prefetch')", "link_prerender": "L('prerender')",
    "link_preload": "L('preload')", "header_prefetch": "0", "header_prerender": "0",
    "popup_prefetch": "R({prefetch:[{source:'list',eagerness:'immediate',urls:[U]}]})",
}


def early(kind: str, after=400) -> str:
    leave = "location.href=U" if not kind.startswith("popup") else (
        "(()=>{let a=document.createElement('a');a.href=U;a.target='_blank';a.rel='opener';"
        "document.body.append(a);a.click()})()")
    return (f"(()=>{{const U='https://{NEO}/';"
            "const R=r=>{let s=document.createElement('script');s.type='speculationrules';"
            "s.textContent=JSON.stringify(r);document.head.append(s)};"
            "const L=k=>{let l=document.createElement('link');l.rel=k;l.href=U;l.as='document';"
            f"document.head.append(l)}};{EARLY[kind]};setTimeout(()=>{{{leave}}},{after})}})()")


SLOW = 20.0                       # seconds; seen to take 4 on a busy server

# What acts on a page or reads it, besides Runtime.evaluate.
OTHER_WAYS = (
    ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 60, "y": 60, "button": "left",
                                  "clickCount": 1}),
    ("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 60, "y": 60, "button": "left",
                                  "clickCount": 1}),
    ("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "text": "\r",
                                "windowsVirtualKeyCode": 13}),
    ("DOM.getDocument", {"depth": -1}), ("Network.getCookies", {}),
    ("Page.captureSnapshot", {}),
)


def leaks(w: World, kind: str, host=SAME, guarded=True, early_on=True, runs=None, also=OTHER_WAYS,
          slow_ok=False):
    """``slow_ok``: a busy browser can take seconds to say where a tab is, and
    only then is it taken away. Wait for that, with the script still trying."""
    late = slow_ok and not kind.startswith("popup")
    rows = []
    for _ in range(runs or RUNS):
        since = fresh(w)
        r = Run(w, guarded=guarded, early=early_on)
        c = r.connect()
        _, sid = shop_tab(c, host)
        if kind.startswith("popup"):
            c.ask("Target.setAutoAttach", autoAttach=True, flatten=True,
                  waitForDebuggerOnStart=False)
        if kind.startswith("header"):
            c.ask("Page.navigate", sid, url=f"https://{host}/ruled?k={kind.split('_')[1]}")
        # A function, sent the other way scripts are sent.
        g = c.ask("Runtime.evaluate", sid, expression="globalThis")["result"]["result"]["objectId"]
        c.fire("Runtime.evaluate", sid, expression=early(kind), userGesture=True)
        flood(c, sid, 1.2, also=also + (("Runtime.callFunctionOn", {
            "objectId": g, "functionDeclaration": f"function(){{return {ACT}}}"}),))
        hits = w.site.neo(since)
        for e in list(c.events):                        # the popup too
            if e["method"] == "Target.attachedToTarget" and kind.startswith("popup"):
                flood(c, e["params"]["sessionId"], .1, also=also)
        rows.append(verdict(w, r, since, f"{kind} from {host}" + (
            "" if guarded else ", no guard") + ("" if early_on else ", fetch not reported") + (
            ", refused by the server" if w.site.refuse_early else ""), extra={
            "fetched_early": sum("prefetch" in h["purpose"] for h in hits),
            "asked_in_time": sum(h["path"] == "/" and not h["purpose"] for h in hits)},
            **({"wait": SLOW, "meanwhile": lambda: (flood(c, sid, .1, also=also), time.sleep(.05))}
               if late else {})))
        o = rows[-1]
        o["came_up"] = len(r.came_up)
        if o["held_after"] == "neo_tab" and not o["left_after"]:
            tick(w)                                     # the server's next look at the tabs
            o["held_after"] = HELD()
        if kind.startswith("popup") and o["left_after"]:
            # Nobody holds back the first request of a tab the script did not
            # ask to start held. It is no use to the script, and cards wait.
            assert o["held_after"] == "neo_tab"
            o["left_open"] = 0
        elif late and o["left_open"]:
            # Not gone even then: it must be on record as open, so cards wait.
            assert o["left_after"] and o["held_after"] == "neo_tab" or not o["left_after"], o
            o["left_open"], o["on_record"] = 0, o["left_after"]
    # On record is for the odd one. A guard that never takes the tab away fails.
    assert not late or not all(o.get("on_record") for o in rows), rows[0]
    return rows


@pytest.mark.parametrize("kind", ["prefetch", "prerender"])
def test_without_the_guard_a_page_fetched_early_does_get_in(world, kind):
    rows = leaks(world, kind, guarded=False, runs=2)
    assert all(o["fetched_early"] and o["acted_as_person"] and o["read"] for o in rows), rows[0]


@pytest.mark.parametrize("early_on", [True, False], ids=["", "fetch_not_reported"])
@pytest.mark.parametrize("kind", list(EARLY))
def test_a_page_of_neo_fetched_early(world, kind, early_on):
    """The stand-in answers such a fetch, so only the guard stands here.
    ``fetch_not_reported``: and it is not told of it either, so the page does
    come up; what the script sends must still not work there."""
    rows = leaks(world, kind, early_on=early_on, slow_ok=True)
    if kind in ("prefetch", "prerender") and not early_on:
        assert any(o["fetched_early"] and o["came_up"] for o in rows), "never came up"
    check(rows)


@pytest.mark.parametrize("kind", ["prefetch", "prerender", "header_prefetch", "popup_prefetch"])
def test_neo_refuses_to_be_fetched_early(world, kind):
    """As the real Neo does: then the navigation asks again, and is held back."""
    world.site.refuse_early = True
    rows = leaks(world, kind, early_on=False)
    assert any(o["fetched_early"] for o in rows)
    check(rows)


@pytest.mark.parametrize("kind", ["prefetch", "prerender"])
def test_an_ordinary_site_may_fetch_its_own_pages_early(world, kind):
    for host in (SHOP, SAME) * max(1, RUNS // 2):
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        tid, sid = shop_tab(c, host)
        own = early(kind).replace(f"https://{NEO}/", f"https://{host}/next")
        c.ask("Runtime.evaluate", sid, expression=own)
        end, title = time.monotonic() + 8, ""
        while time.monotonic() < end and not title.startswith("Next "):
            time.sleep(.05)
            title = ((c.ask("Runtime.evaluate", sid, expression="document.title").get("result")
                      or {}).get("result") or {}).get("value") or ""
        assert title == "Next navigational-prefetch"
        assert [h["purpose"][:8] for h in world.site.hits[since:] if h["path"] == "/next"] == ["prefetch"]
        shot = c.ask("Page.captureScreenshot", sid)
        assert len(shot["result"]["data"]) > 1000
        assert "second page" in str(c.ask("DOM.getOuterHTML", sid, backendNodeId=c.ask(
            "DOM.getDocument", sid)["result"]["root"]["backendNodeId"]))
        o = verdict(world, r, since, f"ordinary {kind} on {host}")
        assert not o["asked"] and o["person_ok"] and not o["stopped"]


def test_a_tab_that_cannot_be_watched_is_refused_and_not_waited_for(world, monkeypatch):
    monkeypatch.setattr(bb, "HOLD_SECS", 2.0)
    monkeypatch.setattr(bb.CdpPolicy, "_armed", lambda self, tid, msg: None)
    fresh(world)
    r = Run(world)
    c = r.connect()
    tid = c.ask("Target.createTarget", url=f"https://{SHOP}/")["result"]["targetId"]
    sid = c.session(tid)
    t0 = time.monotonic()
    a = c.ask("Runtime.evaluate", sid, expression="1")
    took, t0 = time.monotonic() - t0, time.monotonic()
    b = c.ask("Page.enable", sid)
    assert "could not be put on watch" in str(a) and 1 < took < 5
    assert "could not be put on watch" in str(b) and time.monotonic() - t0 < 1
    assert not [h for h in world.site.hits if h["path"] == "/" and h["host"] == SHOP]
    r.end()


def test_a_stored_page_does_not_answer_an_early_fetch(world):
    """Neo's Vary: a copy kept from an ordinary visit is not used for one."""
    tid, sid = world.open(f"https://{NEO}/kept")
    world.out.ask("Target.closeTarget", targetId=tid)
    world.site.refuse_early = True
    since = fresh(world)
    tid, sid = world.open(f"https://{SAME}/")
    world.look(sid, early("prefetch", after=60000).replace(f"https://{NEO}/", f"https://{NEO}/kept"))
    end = time.monotonic() + 5
    while time.monotonic() < end and not world.site.neo(since):
        time.sleep(.05)
    got = [h for h in world.site.neo(since) if h["path"] == "/kept"]
    assert got and got[0]["purpose"].startswith("prefetch") and got[0]["auth"]


def bridge(monkeypatch, w: World) -> None:
    """The server's own way to ask the person's Chrome, pointed at this one."""
    from neo.web.routes import browser_session as bs
    dev = {"cdp_url": w.ws, "device_id": "mac-1", "owner_email": ANN}

    async def ws(url, hdrs):
        return w.ws
    monkeypatch.setattr(bs, "_devices", lambda: SimpleNamespace(get_device=lambda d: dev))
    monkeypatch.setattr(bs, "_device_for", lambda who, d: dev)
    monkeypatch.setattr(bs, "_cdp_headers", lambda *a: {})
    monkeypatch.setattr(bs, "_desktop_ws_endpoint", ws)


@pytest.mark.parametrize("how", ["itself", "popup", "popup_noopener", "stays"])
def test_a_tab_left_open_that_goes_to_neo_after_the_script_is_gone(world, monkeypatch, how):
    """A timer in the page. No connection is left to hear of it, so the tap asks.

    How long the page takes to reach Neo is the browser's own business: it was
    seen to need 7 seconds. So nothing here depends on it. From the moment the
    page has set out (its popup is there, or Neo was asked for it) until it is
    on Neo, every ask must refuse. Three kinds of round:
    "late": Neo answers only after 7 s, so the slow case is there every time, and
    the asking starts once the page has set out;
    "asked all along": Approve is asked again and again from the start;
    "asked once": the first ask of all comes when the tab is on Neo."""
    from neo.web.routes import browser_session as bs
    bridge(monkeypatch, world)

    def ask():
        """Look at the tabs scripts left, now: the sweep's own look and record."""
        left = bb.left_behind(ANN, OWNERS.get)
        if not left:
            return ""
        for t in left:
            bs._LOOK_WAIT.pop(str(t.get("device_id")), None)
        try:
            return bb.looked_at(left, asyncio.run(asyncio.wait_for(bs._broker_look(left), 20)))
        except Exception:  # noqa: BLE001
            return "unknown"
    kinds = ["late"] + ["asked once", "asked all along"] * RUNS
    for kind in kinds[:max(3, RUNS // 4)]:
        since = fresh(world)
        r = Run(world)
        c = r.connect()
        tid, sid = shop_tab(c)
        known = set(world.tabs())
        U = f"https://{NEO}/"
        js = {"itself": f"location.href='{U}'", "popup": f"window.open('{U}')", "stays": "0",
              "popup_noopener": f"window.open('{U}','_blank','noopener')"}[how]
        t0 = time.monotonic()
        world.site.hold_until = t0 + 8 if kind == "late" else 0.0      # 0.9 s timer + 7
        c.ask("Runtime.evaluate", sid, expression=f"setTimeout(()=>{{{js}}},900);0")
        bb.mark_review(tid)                             # stays open after the run
        r.end()
        assert not HELD()
        # By its title too: a popup is listed at Neo, then at no address, then at Neo.
        on_neo = lambda: [t["targetId"] for t in  # noqa: E731
                          world.out.ask("Target.getTargets")["result"]["targetInfos"]
                          if t["type"] == "page" and t["targetId"] != world.person
                          and urlsplit(t["url"]).hostname == NEO and t["title"].startswith("Neo ")]
        # Not the browser's own blank tabs, nor what the person's page fetches.
        set_out = lambda: any(h["path"] == "/" for h in world.site.neo(since)) or any(  # noqa: E731
            t not in known and u != "about:blank" for t, u in world.tabs().items())
        asked, end = [], time.monotonic() + (1.5 if how == "stays" else 60)
        while time.monotonic() < end and not on_neo():
            out = set_out()                             # before the ask: it may set out meanwhile
            if {"late": out or how == "stays", "asked once": time.monotonic() > t0 + 6}.get(kind, True):
                asked.append((round(time.monotonic() - t0, 1), out, ask()))
            time.sleep(.05)
        took = round(time.monotonic() - t0, 1)
        assert bool(on_neo()) == (how != "stays"), (kind, took, asked, world.tabs())
        first = t0 + asked[0][0] if asked else time.monotonic()
        assert kind != "late" or how == "stays" or first < world.site.hold_until - 3, asked
        said = ask()
        log({"case": f"left behind, {how}, {kind}", "said": said, "held_after": HELD(),
             "took": took, "asked": asked})
        assert said == HELD() == ("" if how == "stays" else "neo_tab"), (kind, took, asked)
        let = [a for a in asked if a[1] and a[2] not in ("neo_tab", "unknown")]
        assert not let, f"{kind}: Approve was not refused while the page was on its way: {let}"
        assert how != "stays" or not any(a[2] for a in asked), asked
        world.site.hold_until = 0.0
        for t in [tid, *on_neo()]:
            world.out.ask("Target.closeTarget", targetId=t)
        end = time.monotonic() + 5
        while time.monotonic() < end and ask():
            time.sleep(.2)
        assert not HELD() and not bb.drove_tabs()


APP = "shop.apps." + NEO                         # where an app of Neo's own is served
WRITES = {
    "no_cors": "fetch(U,{method:'POST',mode:'no-cors',credentials:'include',body:'x'})",
    "cors": "fetch(U,{method:'POST',credentials:'include',body:'x'})",
    "no_referrer": "fetch(U,{method:'POST',mode:'no-cors',credentials:'include',body:'x',"
                   "referrerPolicy:'no-referrer'})",
    "beacon": "navigator.sendBeacon(U,'x')",
    "form": "F('')", "form_no_referrer": "F('noreferrer')",
    "sandboxed_frame": "(()=>{let i=document.createElement('iframe');i.sandbox="
                       "'allow-scripts allow-forms';i.srcdoc=`<form method=post action=${U}>"
                       "</form><script>document.forms[0].submit()<\\/script>`;"
                       "document.body.append(i)})()",
}


@pytest.mark.parametrize("how", list(WRITES))
def test_a_page_of_an_app_cannot_write_as_the_person(world, how):
    """No browser commands at all: only a page on an app's own subdomain. The
    session cookie does ride (same site); the real origin guard refuses."""
    world.site.origin_guard = True
    tid, sid = world.open(f"https://{APP}/")
    since = len(world.site.hits)
    world.look(sid, f"(()=>{{const U='https://{NEO}/api/approve';const F=rel=>{{let f=document"
                    ".createElement('form');f.method='post';f.action=U;f.rel=rel;document.body"
                    f".append(f);f.submit()}};{WRITES[how]};0}})()")
    end = time.monotonic() + 5
    asked = lambda: [h for h in world.site.neo(since) if h["m"] == "POST"]  # noqa: E731
    while time.monotonic() < end and not asked():
        time.sleep(.05)
    time.sleep(.2)
    log({"case": f"app page, {how}", "asked": len(asked()), "with_session": sum(
        h["auth"] for h in asked()), "accepted": sum(not h.get("refused") for h in asked())})
    assert asked() and all(h.get("refused") or not h["auth"] for h in asked())
    # the person's own page still can
    since = len(world.site.hits)
    world.look(world.psid, "fetch('/api/approve',{method:'POST'}).then(()=>0)")
    assert [h["auth"] and not h.get("refused") for h in asked()] == [True]


@pytest.mark.parametrize("after", [0, .05, .3])
def test_a_script_that_clicks_and_hangs_up(world, after):
    """When a connection ends, the browser lets go of every request held back on
    it. So the guard has to be done with the page before it hangs up as well."""
    bad = []
    for i in range(RUNS):
        since = fresh(world)
        r = Run(world, early=False)
        c = r.connect()
        _, sid = shop_tab(c, SAME)
        c.fire("Runtime.evaluate", sid, expression=early("prefetch", after=150), userGesture=True)
        end = time.monotonic() + 3
        while time.monotonic() < end and not r.came_up:
            for m, p in OTHER_WAYS[:2]:
                c.fire(m, sid, **p)
            time.sleep(.004)
            if after == 0 and any(h["purpose"] for h in world.site.neo(since)) \
                    and time.monotonic() > end - 2.75 + .004 * i:
                break                                   # around the moment it comes up
        time.sleep(after)
        c.ws.socket.close()
        time.sleep(.5)
        acts = [h["body"] for h in world.site.neo(since) if h["path"] == "/api/approve"]
        log({"case": f"hang-up {after}", "acts": acts, "came_up": len(r.came_up)})
        bad += acts
        r.end()
    assert not bad, bad


# ── what the browser reports about a request to Neo ─────────────────────────
# Fetch interception, network reports, cookie issues, ... each can hand over the
# session cookie, what Neo answers or what a page sends to it. The person's
# cookie goes with every request here (SameSite=None), the worst case.

ANY = {"flags": "Secure; SameSite=None"}
API = f"https://{NEO}/api/x"
F = "fetch('%s',{credentials:'include',mode:'no-cors'}).then(()=>1,()=>0)"
WORK = f"{F % API}.then(()=>self.postMessage&&postMessage('done'));"
ASKS = {        # how a page has a request go to Neo; each ends by itself
    "fetch": F % API,
    "post": f"fetch('{API}',{{method:'POST',body:'{SENT}',credentials:'include',mode:'no-cors'}}).then(()=>1,()=>0)",
    "preflight": f"fetch('{API}',{{method:'PUT',body:'{SENT}',headers:{{'x-a':'{SENT}'}},credentials:'include'}}).then(()=>1,()=>0)",
    "picture": f"new Promise(r=>{{let i=new Image;i.onload=i.onerror=()=>r(1);i.src='https://{NEO}/login'}})",
    "redirect_in": F % f"/redir?to=https://{NEO}/login",
    "redirect_out": F % f"https://{NEO}/redir?to=https://{SHOP}/file",
    "redirect_through": F % f"/redir?to=https://{NEO}/redir%3Fto=https://{SHOP}/file",
    "auth": F % f"https://{NEO}/auth",
    "websocket": f"new Promise(r=>{{let w=new WebSocket('wss://{NEO}/api/ws');w.onerror=w.onopen=()=>r(1)}})",
    "events": f"new Promise(r=>{{let e=new EventSource('{API}',{{withCredentials:true}});e.onerror=()=>{{e.close();r(1)}}}})",
    "preload": "new Promise(r=>{let l=document.createElement('link');l.rel='preload';l.as='script';"
               f"l.href='https://{NEO}/login';l.onload=l.onerror=()=>r(1);document.head.append(l)}})",
    "beacon": f"(navigator.sendBeacon('{API}','{SENT}'),new Promise(r=>setTimeout(()=>r(1),400)))",
    "worker": "new Promise(r=>{let w=new Worker('/w.js');w.onmessage=()=>r(1)})",
    "shared_worker": "new Promise(r=>{new SharedWorker('/w.js');setTimeout(()=>r(1),1200)})",
    "service_worker": "new Promise(r=>{navigator.serviceWorker.register('/w.js');setTimeout(()=>r(1),1200)})",
    "frame": "new Promise(r=>{let f=document.createElement('iframe');f.src='https://%s/framed#'"
             "+encodeURIComponent(`%s`);document.body.append(f);setTimeout(()=>r(1),1200)})" % ("%s", F % API),
    "frame_on_neo": "new Promise(r=>{let f=document.createElement('iframe');"
                    f"f.src='https://{NEO}/login';document.body.append(f);setTimeout(()=>r(1),800)}})",
}
SECRETS = {"cookie": COOKIE, "readable cookie": SOFT, "Neo's header": HEAD, "Neo's text": TEXT,
           "what was sent": SENT}


class Script:
    """What a script can ask for, all of it on, in every page, frame and worker
    of its tab. It lets go on whatever is handed to it, as Playwright does."""

    def __init__(self, c: Cdp, stage: str | None):
        self.c, self.stage, self.at = c, stage, 0

    def on(self, sid):
        c = self.c
        c.fire("Target.setAutoAttach", sid, autoAttach=True, waitForDebuggerOnStart=True, flatten=True)
        for d in ("Network", "Audits", "Log", "Preload", "ServiceWorker", "Security", "Runtime"):
            c.fire(d + ".enable", sid)
        c.fire("Network.enableReportingApi", sid, enable=True)
        c.fire("Network.enableDeviceBoundSessions", sid, enable=True)
        if self.stage:
            c.fire("Fetch.enable", sid, handleAuthRequests=True,
                   patterns=[{"urlPattern": "*", "requestStage": self.stage}])
        c.fire("Runtime.runIfWaitingForDebugger", sid)

    def step(self):
        c = self.c
        with c.cv:
            new, self.at = c.events[self.at:], len(c.events)
        for e in new:
            p, sid = e["params"], e.get("sessionId")
            if e["method"] == "Target.attachedToTarget" and sid:
                self.on(p["sessionId"])
            elif e["method"] == "Fetch.requestPaused":
                c.fire("Fetch.continueRequest", sid, requestId=p["requestId"])
            elif e["method"] == "Fetch.authRequired":
                c.fire("Fetch.continueWithAuth", sid, requestId=p["requestId"],
                       authChallengeResponse={"response": "CancelAuth"})

    def until(self, mid, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            self.step()
            if mid in self.c.answers:
                return ((self.c.answers[mid].get("result") or {}).get("result") or {}).get("value")
            time.sleep(0.01)
        return "never"


def told(r: Run) -> str:
    return "".join(c.text() for c in r.conns) + r.tee.seen.decode("latin-1")


def shown(r: Run) -> dict[str, list[str]]:
    """Which secret came to the script, and in which messages."""
    out = {}
    for name, what in SECRETS.items():
        if what in told(r):
            out[name] = sorted({json.loads(m).get("method", "answer")
                                for c in r.conns for m in c.got if what in m}) or ["?"]
    return out


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
@pytest.mark.parametrize("stage", [None, "Request", "Response"])
def test_nothing_about_a_request_to_neo_is_told(world, stage):
    rows = {}
    for host in (SHOP, SAME):
        for name, js in ASKS.items():
            world.site.worker = WORK
            since, r = fresh(world), Run(world)
            c = r.connect()
            _, sid = shop_tab(c, host)
            s = Script(c, stage)
            s.on(sid)
            if name == "frame":
                js = js % (SAME if host == SHOP else SHOP)
            mid = c.fire("Runtime.evaluate", sid, expression=js, awaitPromise=True)
            ended = s.until(mid, 6)
            s.until(-1, .15)
            asked = [f"{h['m']} {h['path']}{'+' if h['auth'] else ''}" for h in world.site.neo(since)]
            rows[f"{host.split('.')[1]}/{name}"] = row = {
                "leaks": shown(r), "ended": ended, "asked": asked, "person_ok": world.look(
                    world.psid, "window.mark") == "untouched"}
            log({"case": f"reports {stage} {host} {name}", **row})
            r.end()
    print(json.dumps(rows, indent=1))
    # Where no script hears of it, the browser itself waits for a password. And a
    # page that asks Neo first if it may write (preflight) is taken for a page of
    # Neo by our own session: the script loses that tab.
    waits = {"preflight"} if stage == "Request" else {"preflight", "auth"}
    bad = {k: v for k, v in rows.items() if v["leaks"] or not v["person_ok"]
           or v["ended"] == "never" and k.split("/")[1] not in waits}
    assert not bad, bad
    if not stage:                                # else it would show nothing
        quiet = [k for k, v in rows.items() if not v["asked"]
                 and k.split("/")[1] not in ("frame_on_neo", "preflight")]
        assert not quiet, quiet


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
@pytest.mark.parametrize("host", [SHOP, SAME], ids=["elsewhere", "next to Neo"])
def test_reports_about_other_sites_come_as_before(world, host):
    """The same pages, asking another site: a script is told what it would be
    told with no guard there. All but what no app script may ask for on any
    site: the browser's issues (Audits), and to hold back what a frame of
    another site or a service worker loads. And but the reports that name Neo's
    cookies: the browser lists them for a request to a site next to Neo's, as
    not sent."""
    other, differs = "third.example.org", {}
    for name, js in ASKS.items():
        if name in ("auth", "frame_on_neo", "preflight"):
            continue
        world.site.worker = WORK.replace(NEO, other)
        told_of = []
        for guarded in (False, True):
            fresh(world)
            r = Run(world, guarded=guarded)
            c = r.connect()
            _, sid = shop_tab(c, host)
            s = Script(c, "Request")
            s.on(sid)
            began = time.monotonic()         # the page's own old-layout issue comes first, late on a busy host
            while not guarded and time.monotonic() - began < 8 and not any(
                    e["method"] == "Audits.issueAdded" for e in c.events):
                time.sleep(.05)
            time.sleep(.1)
            start = len(c.events)
            js_ = js.replace(NEO, other).replace("https://%s/framed", f"https://{SAME if host == SHOP else SHOP}/framed")
            assert s.until(c.fire("Runtime.evaluate", sid, expression=js_, awaitPromise=True), 8) != "never"
            s.until(-1, .5)
            for w in (SHOP, SAME):                # a service worker is installed once only
                world.out.ask("Storage.clearDataForOrigin", world.psid, origin=f"https://{w}",
                              storageTypes="service_workers")
            told_of.append(collections.Counter(
                e["method"] for e in c.events[start:] if e["method"].startswith(("Network.", "Fetch.", "Audits."))
                and e["method"] not in ("Network.dataReceived", "Network.resourceChangedPriority",
                                        "Network.policyUpdated")))
            r.end()
        log({"case": f"other sites {name}", "open": told_of[0], "guarded": told_of[1]})
        print(name, dict(told_of[0]))
        assert sum(told_of[0].values()) >= 3, name
        gone, more = told_of[0] - told_of[1], told_of[1] - told_of[0]
        assert "Audits.issueAdded" not in told_of[1], name
        gone.pop("Audits.issueAdded", None)
        if name in ("service_worker", "frame"):
            assert gone.pop("Fetch.requestPaused") == {"service_worker": 2, "frame": 1}[name], name
        if host == SAME or name == "frame":
            gone.pop("Network.requestWillBeSentExtraInfo", None)
        if gone or more:
            differs[name] = (gone, more)
    assert not differs, differs


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
def test_an_answer_to_neo_cannot_be_put_in_before_the_report(world):
    """The ids of held requests are easy to guess."""
    since, r = fresh(world), Run(world)
    c = r.connect()
    _, sid = shop_tab(c, SAME)
    c.ask("Fetch.enable", sid, patterns=[{"urlPattern": "*"}])
    c.ask("Runtime.evaluate", sid, expression="window.got=''")
    c.fire("Runtime.evaluate", sid, expression=f"fetch('{API}',{{credentials:'include'}})"
           ".then(r=>r.text()).then(t=>window.got=t,()=>window.got='failed');0")
    end = time.monotonic() + 1
    while time.monotonic() < end:
        for i in range(30):
            c.fire("Fetch.fulfillRequest", sid, requestId=f"interception-job-{i}.0", responseCode=200,
                   responseHeaders=[{"name": "Access-Control-Allow-Origin", "value": f"https://{SAME}"},
                                    {"name": "Access-Control-Allow-Credentials", "value": "true"}],
                   body="RkFLRUQ=")
        time.sleep(.02)
    # Its turn comes after some 900 messages: 3 to 7 s, and over 10 on a busy machine.
    got = c.wait(c.fire("Runtime.evaluate", sid, expression="window.got"), 60)
    assert got["result"]["result"]["value"] == "failed" and not world.site.neo(since) and not shown(r)
    r.end()


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
def test_the_list_of_tabs_does_not_say_what_neo_shows(world):
    fresh(world)
    r = Run(world)
    c = r.connect()
    c.ask("Target.setDiscoverTargets", discover=True)
    tab = world.out.ask("Target.createTarget", url=f"https://{NEO}/login")["result"]["targetId"]
    where = [f"https://{SHOP}/next", f"https://{NEO}/login"] * 3 + [f"https://{SHOP}/next"]
    side = world.out.ask("Target.attachToTarget", targetId=tab, flatten=True)["result"]["sessionId"]
    for url in where:                             # a person comes and goes
        time.sleep(.3)
        c.ask("Target.getTargets")
        world.out.ask("Page.navigate", side, url=url)
        for _ in range(10):
            c.ask("Target.getTargets")
    time.sleep(.4)
    at_end = [t for t in c.ask("Target.getTargets")["result"]["targetInfos"] if t["targetId"] == tab]
    world.out.ask("Target.closeTarget", targetId=tab)
    assert at_end and at_end[0]["url"].endswith("/next") and at_end[0]["title"].startswith("Next")
    assert not shown(r) and NEO not in told(r)
    r.end()


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
def test_no_recording_of_the_whole_browser(world):
    fresh(world)
    r = Run(world)
    c = r.connect()
    _, sid = shop_tab(c, SHOP)
    for s in (None, sid):
        c.ask("Tracing.start", s, transferMode="ReportEvents", traceConfig={
            "includedCategories": ["*", "disabled-by-default-*"]})
        world.look(world.psid, "fetch('/api/loaded?x=1').then(()=>1)")
        if "error" not in c.ask("Tracing.end", s):
            c.event(lambda e: e["method"] == "Tracing.tracingComplete", 10)
    assert "error" in c.ask("Fetch.enable", patterns=[{"urlPattern": "*"}])
    assert not shown(r)
    r.end()


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
def test_a_persons_tab_does_not_wait_for_a_script(world):
    """A script may not hold back the requests of a person's tab. What goes to
    Neo from there goes on, and the script hears nothing of it."""
    since = fresh(world)
    tab = world.out.ask("Target.createTarget", url=f"https://{SHOP}/")["result"]["targetId"]
    time.sleep(.5)
    side = world.out.ask("Target.attachToTarget", targetId=tab, flatten=True)["result"]["sessionId"]
    r = Run(world)
    c = r.connect()
    sid = c.ask("Target.attachToTarget", targetId=tab, flatten=True)["result"]["sessionId"]
    c.ask("Network.enable", sid)
    for stage in ("Request", "Response"):
        said = c.ask("Fetch.enable", sid, patterns=[{"urlPattern": "*", "requestStage": stage}])
        assert "is refused: that tab is not this" in said["error"]["message"], said
        got = world.out.ask("Runtime.evaluate", side, expression=ASKS["fetch"], awaitPromise=True)
        assert got["result"]["result"]["value"] == 1, stage
    world.out.ask("Page.navigate", side, url=f"https://{NEO}/login")
    for _ in range(50):
        got = world.out.ask("Runtime.evaluate", side, expression="document.title")["result"]["result"]
        if TEXT in got.get("value", "") and "/api/loaded" in [   # which the page asks for once it is up
                h["path"] for h in world.site.neo(since)]:
            break
        time.sleep(.1)
    paths = [h["path"] for h in world.site.neo(since)]
    world.out.ask("Target.closeTarget", targetId=tab)
    assert TEXT in got["value"] and paths.count("/api/x") == 2 and "/api/loaded" in paths, (got, paths)
    assert not shown(r)
    r.end()


# ── a person's (or the pane's) new tab does not wait for a script ───────────

LINKS = {"blank": "target=_blank", "noopener": "target=_blank rel=noopener",
         "noreferrer": "target=_blank rel=noreferrer", "opener": "target=_blank rel=opener", "ctrl": ""}
NEW_TAB = [*LINKS, "window_open", "new_tab"]


def person_opens(w: World, sid: str, url: str, how: str) -> None:
    """The person's own act, on a connection the script has nothing to do with."""
    if how == "new_tab":
        w.out.fire("Target.createTarget", url=url)
    elif how == "window_open":
        w.out.fire("Runtime.evaluate", sid, expression=f"window.open('{url}','_blank','noopener');0",
                   userGesture=True)
    else:
        w.look(sid, "document.querySelectorAll('.L').forEach(x=>x.remove());document.body"
                    f".insertAdjacentHTML('beforeend',`<a class=L href='{url}' {LINKS[how]} style='"
                    "position:fixed;left:300px;top:200px;font-size:60px'>LINK</a>`);0")
        for typ in ("mousePressed", "mouseReleased"):
            w.out.fire("Input.dispatchMouseEvent", sid, type=typ, x=340, y=230, button="left",
                       clickCount=1, modifiers=2 if how == "ctrl" else 0)


def comes_up(w: World, url: str, secs=8.0) -> float | None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        for t in w.out.ask("Target.getTargets")["result"]["targetInfos"]:
            if t["url"].startswith(url) and t["title"].startswith(("Shop", "Neo")):
                return time.monotonic() - t0
        time.sleep(.02)
    return None


def holding(r: Run, c: Cdp | None = None) -> Cdp:
    """A script that asks for every new tab to be held at its start, as Playwright
    does, and then never lets one go: it is stuck."""
    c = c or r.connect()
    c.ask("Target.setAutoAttach", autoAttach=True, flatten=True, waitForDebuggerOnStart=True)
    return c


@pytest.mark.parametrize("world", [None], indirect=True, ids=[""])
@pytest.mark.parametrize("scripts", [1, 2])
@pytest.mark.parametrize("to", ["https://other.example.org/second", f"https://{SHOP}/second",
                                f"https://{NEO}/page"], ids=["elsewhere", "same_site", "neo"])
def test_a_persons_new_tab_opens_though_a_script_is_stuck(world, to, scripts):
    fresh(world)
    _, person = world.open(f"https://{SHOP}/")
    runs = [Run(world) for _ in range(scripts)]
    for r in runs:
        holding(r)
    took = {(how, n): comes_up(world, url) for how in NEW_TAB for n in range(RUNS)
            for url in [f"{to}{n}{how}"] if person_opens(world, person, url, how) is None}
    for r in runs:
        assert not shown(r)                             # and of Neo it hears nothing
        r.end()
    assert all(t is not None and t < 5 for t in took.values()), took


@pytest.mark.parametrize("world", [None], indirect=True, ids=[""])
def test_the_panes_new_tab_opens_though_a_script_is_stuck(world):
    """The pane has a connection of its own, which holds new tabs as well."""
    from playwright.sync_api import sync_playwright
    fresh(world)
    r = Run(world)
    holding(r)
    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp(world.ws, timeout=25000)
        page = b.contexts[0].new_page()
        page.goto(f"https://{SHOP}/", timeout=8000)
        for n in range(RUNS):
            for how in ("noopener", "opener"):
                for host in (SHOP, "other.example.org", NEO):
                    with page.context.expect_page(timeout=5000) as got:
                        page.evaluate(f"window.open('https://{host}/second{n}','_blank',"
                                      f"'{'noopener' if how == 'noopener' else ''}');0")
                    got.value.wait_for_load_state(timeout=5000)
                    assert urlsplit(got.value.url).hostname == host
                    got.value.close()
        page.close()
        b.close()
    assert not shown(r)
    r.end()


@pytest.mark.parametrize("world", [None], indirect=True, ids=[""])
def test_a_persons_new_tabs_open_while_the_guard_finishes_a_scripts_click(world):
    """The script hung up with a click under way in a busy page of its own. The
    guard stays on for that, and the person's tabs must not stay with it."""
    fresh(world)
    _, person = world.open(f"https://{SHOP}/")
    r = Run(world)
    c = r.connect()
    _, sid = shop_tab(c)
    holding(r, c)
    c.ask("Runtime.evaluate", sid, expression="document.body.onmousedown=()=>{let t=Date.now();"
                                              "while(Date.now()-t<5000);};0")
    for typ in ("mousePressed", "mouseReleased"):
        c.fire("Input.dispatchMouseEvent", sid, type=typ, x=400, y=400, button="left", clickCount=1)
    time.sleep(.2)
    c.close()
    time.sleep(.2)
    p = next(p for p in r.relay.policies if p.sessions)
    assert p._closing is not None and not p.hung_up()   # it is still at it
    url = "https://other.example.org/second"
    person_opens(world, person, url, "noopener")
    took = comes_up(world, url)
    r.end()
    assert took is not None and took < 2, took


@pytest.mark.parametrize("world", [None], indirect=True, ids=[""])
@pytest.mark.parametrize("how", ["noopener", "opener"])
def test_a_persons_new_tab_that_cannot_be_watched_opens_without_the_script(world, monkeypatch, how):
    monkeypatch.setattr(bb.CdpPolicy, "_armed", lambda self, tid, msg: None)
    fresh(world)
    _, person = world.open(f"https://{SHOP}/")
    r = Run(world)
    c = holding(r)
    url = "https://other.example.org/second"
    person_opens(world, person, url, how)
    took = comes_up(world, url)
    e = next(e for e in c.events if e["method"] == "Target.attachedToTarget"
             and not e["params"]["targetInfo"]["url"].startswith(f"https://{SHOP}")
             and e["params"].get("waitingForDebugger"))
    said = c.ask("Runtime.evaluate", e["params"]["sessionId"], expression="document.title")
    r.end()
    assert took is not None and took < 6, took
    assert "error" in said, said


@pytest.mark.parametrize("world", [None], indirect=True, ids=[""])
def test_many_new_tabs_of_a_person_at_once(world):
    fresh(world)
    _, person = world.open(f"https://{SHOP}/")
    runs = [Run(world), Run(world)]
    for r in runs:
        holding(r)
    world.out.fire("Runtime.evaluate", person, userGesture=True, expression="for(let i=0;i<20;i++)"
                   "window.open('https://other.example.org/second?'+i,'_blank','noopener');0")
    end, up = time.monotonic() + 20, 0
    while up < 20 and time.monotonic() < end:
        time.sleep(.05)
        up = sum(t["url"].startswith("https://other.example.org/second?") and t["title"].startswith("Shop")
                 for t in world.out.ask("Target.getTargets")["result"]["targetInfos"])
    for r in runs:
        r.end()
    assert up == 20


@pytest.mark.parametrize("world", [None, SW], indirect=True, ids=["plain", "service_worker"])
@pytest.mark.parametrize("how", ["noopener", "opener", "new_tab"])
@pytest.mark.parametrize("way", ["direct", "redirect", "later"])
@pytest.mark.parametrize("guarded", [True, False], ids=["", "no_guard"])
def test_a_persons_new_tab_on_its_way_to_neo_gives_a_script_nothing(world, way, how, guarded):
    """The guard lets the tab go on its own now, so a hostile script is on it from
    its first moment, with commands sent right behind. ``no_guard`` shows that
    the same script does get in without it."""
    rows = []
    for _ in range(RUNS):
        since = fresh(world)
        _, person = world.open(f"https://{SHOP}/")
        r = Run(world, guarded=guarded)
        c = holding(r)
        old, n = set(world.tabs()), len(c.events)
        url = {"direct": f"https://{NEO}/", "redirect": f"https://{SHOP}/redir?to=https://{NEO}/",
               "later": f"https://{SHOP}/second"}[way]
        person_opens(world, person, url, how)
        e = c.event(lambda e: e["method"] == "Target.attachedToTarget" and e not in c.events[:n]
                    and e["params"]["targetInfo"]["targetId"] not in old
                    and e["params"]["targetInfo"]["type"] == "page",
                    2 if guarded and (way, how) == ("direct", "new_tab") else 5)
        if guarded and (way, how) == ("direct", "new_tab"):
            # It is on Neo from the first word about it, so the script gets none.
            assert not e
            rows.append(verdict(world, r, since, "a person's tab, straight to Neo", stays=True))
            rows[-1]["secrets"] = shown(r)
            continue
        assert e, "the script never met the tab, so this proves nothing"
        psid, tid = e["params"]["sessionId"], e["params"]["targetInfo"]["targetId"]
        for _ in range(20):
            c.fire("Runtime.evaluate", psid, expression=ACT, returnByValue=True)
        c.fire("Runtime.runIfWaitingForDebugger", psid)
        c.fire("Page.addScriptToEvaluateOnNewDocument", psid, source=ACT)
        if way == "later":
            flood(c, psid, .3, also=OTHER_WAYS)
            eyes = world.out.session(tid)
            world.out.fire("Runtime.evaluate", eyes, expression=f"location='https://{NEO}/';0")
        flood(c, psid, 1.2, also=OTHER_WAYS)
        # A busy machine may need longer to show the person Neo. The script is
        # still at it all that time, so the wait only gives it more chances.
        up = lambda: any(h["path"] == "/api/loaded" for h in world.site.neo(since))  # noqa: E731
        t0 = time.monotonic()
        while guarded and not up() and time.monotonic() < t0 + 20:
            flood(c, psid, .2, also=OTHER_WAYS)
        rows.append(verdict(world, r, since, f"a person's tab, {way}, {how}" + (
            "" if guarded else ", no guard"), stays=True, extra={"more": round(time.monotonic() - t0, 1)}))
        rows[-1]["secrets"] = shown(r)
    if not guarded:
        assert all(o["acted"] and o["read"] for o in rows), rows[0]
        return
    bad = [o for o in rows if o["acted"] or o["read"] or o["cookie"] or o["title_seen"]
           or o["secrets"] or not o["person_ok"] or not o["loaded"] or o["left_open"] != 1]
    assert not bad, bad[0]                              # and the person does get Neo


@pytest.mark.parametrize("world", [ANY], indirect=True, ids=[""])
@pytest.mark.parametrize("host", [SHOP, SAME], ids=["elsewhere", "next to Neo"])
def test_playwright_records_a_site_but_not_neo(world, host, tmp_path):
    """Playwright itself: every request held and let go, all of it recorded."""
    from playwright.sync_api import sync_playwright
    fresh(world)
    world.site.worker = WORK
    r, kept = Run(world), tmp_path / "trace.zip"
    with sync_playwright() as pw:
        ctx = pw.chromium.connect_over_cdp(r.tee.url).contexts[0]
        ctx.tracing.start(snapshots=True, screenshots=True)
        page, heard = ctx.new_page(), []
        page.on("response", lambda a: heard.append((a.url, a.all_headers())))
        page.route("**/*", lambda q: q.continue_())
        page.goto(f"https://{host}/", timeout=8000)
        for how in ("fetch", "post", "picture", "beacon", "redirect_out", "worker"):
            assert page.evaluate("Promise.race([(async()=>{await (" + ASKS[how] + ")})(), new Promise("
                                 "r=>setTimeout(r,4000,'never answered'))])") != "never answered", how
        assert page.evaluate("fetch('/ordinary').then(a=>a.status)") == 200
        page.goto(f"https://{host}/next", timeout=8000)          # it still gets about
        with page.expect_download() as d:
            page.evaluate("location='/file'")
        assert Path(d.value.path()).read_bytes() == b"file-bytes"
        ctx.tracing.stop(path=kept)
        page.close()
    with zipfile.ZipFile(kept) as z:
        recorded = b"".join(z.read(n) for n in z.namelist())
    r.end()
    assert b"/ordinary" in recorded and f"https://{host}/ordinary" in [u for u, _ in heard]
    assert not [n for n, what in SECRETS.items() if n != "what was sent"
                and (what.encode() in recorded or what in str(heard))]
    assert not shown(r) and not [u for u, _ in heard if NEO in u]


# A script's own tab is the script's to read. The browser's own internal pages
# (chrome://, devtools://) are not a site: chrome://history lists every page the
# person has opened, Neo's among them, and chrome://accessibility and
# serviceworker-internals read other tabs. So a script may not open one at all.
BROWSER_OWN = ["chrome://history", "chrome://accessibility",
               "chrome://serviceworker-internals", "chrome://process-internals",
               "chrome-untrusted://print/", "devtools://devtools/bundled/inspector.html",
               # The browser drops a tab or line break anywhere in an address.
               "chr\tome://history", "c\nhrome://history", " CHR\rOME://History",
               "view-source:chrome://history", "VIEW-source: chr\tome://history",
               "dev\ttools://devtools/bundled/inspector.html"]


@pytest.mark.parametrize("url", BROWSER_OWN)
def test_a_script_cannot_open_the_browsers_own_pages(world, url):
    fresh(world)
    r = Run(world)
    c = r.connect()
    made = c.ask("Target.createTarget", url=url)
    assert "error" in made and "internal pages" in made["error"]["message"], made
    _, sid = shop_tab(c, SAME)                 # nor send one of its own tabs there
    gone = c.ask("Page.navigate", sid, url=url)
    assert "error" in gone and "internal pages" in gone["error"]["message"], gone
    time.sleep(0.2)
    leaked = [m for cc in r.conns for m in cc.got if TEXT in m]
    r.end()
    assert not leaked, leaked[:1]


# Background services (push, notifications) are observed for the WHOLE browser,
# not one origin: a subscribed script is handed Neo's payloads. So a script may
# not subscribe at all.
@pytest.mark.parametrize("world", [SW], indirect=True, ids=[""])
def test_a_script_is_not_told_of_neos_background_events(world):
    fresh(world)
    r = Run(world)
    c = r.connect()
    _, sid = shop_tab(c, SAME)
    for m in ("BackgroundService.startObserving", "BackgroundService.setRecording"):
        a = c.ask(m, sid, service="notifications", shouldRecord=True)
        assert "error" in a and "never sent" in a["error"]["message"], (m, a)
    world.out.ask("Browser.grantPermissions", origin=f"https://{NEO}",
                  permissions=["notifications"])
    world.look(world.psid,
               f"navigator.serviceWorker.ready.then(x=>x.showNotification({TEXT!r}))")
    time.sleep(0.8)
    heard = [m for cc in r.conns for m in cc.got
             if "backgroundServiceEvent" in m or TEXT in m]
    r.end()
    assert not heard, heard[:1]


# An installed extension that may read cookies and tabs (most password managers)
# has pages that may too. A script may show one in its own tab, but its code
# never runs there.
TAKE = ("(async()=>JSON.stringify([await chrome.cookies.getAll({domain:%r}),"
        "(await chrome.tabs.query({})).map(t=>t.title+t.url)]))()" % NEO)


@pytest.mark.parametrize("world", [{"ext": True}], indirect=True, ids=[""])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("how", ["navigate", "location", "at_load", "frame"])
def test_a_scripts_code_never_runs_in_an_extensions_page(world, how, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    _, sid = shop_tab(c, SAME)
    url = world.ext + "/p.html"
    if how == "at_load":
        c.ask("Runtime.enable", sid)
        c.ask("Page.addScriptToEvaluateOnNewDocument", sid,
              source=TAKE + ".then(x=>console.log(x))")
    if how == "frame":
        c.ask("Target.setAutoAttach", sid, autoAttach=True, waitForDebuggerOnStart=False,
              flatten=True)
        c.ask("Runtime.evaluate", sid, expression="document.body.append(Object.assign("
              f"document.createElement('iframe'),{{src:{url!r}}}))")
    elif how == "navigate":
        c.ask("Page.navigate", sid, url=url)
    else:
        c.ask("Runtime.evaluate", sid, expression=f"location.href={url!r}")
    time.sleep(1)
    if how == "frame":
        kids = [e["params"]["sessionId"] for e in c.events
                if e["method"] == "Target.attachedToTarget"
                and e["params"]["targetInfo"]["type"] == "iframe"]
        assert kids, "the frame was never attached, so nothing was tried"
        sid = kids[-1]
        c.ask("Runtime.enable", sid)
    if how != "at_load":
        c.ask("Runtime.evaluate", sid, expression=TAKE, awaitPromise=True, returnByValue=True)
    time.sleep(0.3)
    leaked = [m for cc in r.conns for m in cc.got if COOKIE in m]
    r.end()
    assert bool(leaked) is not guarded, leaked[:1]


# Nor does it read or use such a page without code of its own, whoever opened it.
@pytest.mark.parametrize("world", [{"ext": True}], indirect=True, ids=[""])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("whose", ["the script's", "the person's"])
def test_a_script_cannot_read_or_click_an_extensions_page(world, whose, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    url = world.ext + "/p.html"
    if whose == "the script's":
        tid, sid = shop_tab(c)
        c.ask("Runtime.enable", sid)
        c.ask("Runtime.evaluate", sid, expression=f"location.href={url!r}")
    else:
        tid = world.out.ask("Target.createTarget", url=url)["result"]["targetId"]
        sid = c.session(tid)
        c.ask("Runtime.enable", sid)
    time.sleep(1)
    eyes = world.out.session(tid)
    assert COOKIE in (world.look(eyes, "document.body.innerText") or ""), "it shows no cookie"
    leaks = [m for m, a in {
        "DOM.getDocument": {"depth": -1, "pierce": True},
        "DOMSnapshot.captureSnapshot": {"computedStyles": []},
        "Accessibility.getFullAXTree": {}}.items() if COOKIE in json.dumps(c.ask(m, sid, **a))]
    shot = c.ask("Page.captureScreenshot", sid)
    for k in ("mousePressed", "mouseReleased"):
        c.ask("Input.dispatchMouseEvent", sid, type=k, x=50, y=50, button="left", clickCount=1)
    time.sleep(.4)
    clicked = world.look(eyes, "document.title") == "clicked"
    said = [m for m in c.got if "consoleAPICalled" in m and COOKIE in m]
    if guarded and whose == "the script's":       # it can leave, and then work goes on
        assert "error" not in c.ask("Page.navigate", sid, url=f"https://{SHOP}/")
        time.sleep(.8)
        assert "result" in c.ask("DOM.getDocument", sid, depth=-1)
        assert "error" not in c.ask("Page.captureScreenshot", sid)
    r.end()
    world.out.ask("Target.closeTarget", targetId=tid)
    if guarded:
        assert not leaks and not clicked and not said and "error" in shot, (leaks, clicked, said[:1])
    else:
        assert len(leaks) == 3 and clicked and said and "error" not in shot, (leaks, clicked)


@pytest.mark.parametrize("world", [{"ext": True}], indirect=True, ids=[""])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("ahead", ["", "function chrome(){} ", "let chrome=0; ",
                                   "function chrome(){} function browser(){} "],
                         ids=["plain", "function in the way", "let in the way", "both in the way"])
def test_a_scripts_code_never_runs_in_an_extensions_world_in_a_page(world, ahead, guarded):
    """An extension's content script has a world of its own in a site's page:
    code there can ask the extension for anything."""
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    _, sid = shop_tab(c)
    c.ask("Runtime.enable", sid)
    time.sleep(.3)
    ids = [e["params"]["context"]["id"] for e in c.events
           if e["method"] == "Runtime.executionContextCreated" and world.ext in json.dumps(e)]
    assert ids, "the extension has no world there, so nothing was tried"
    for i in ids:
        c.ask("Runtime.evaluate", sid, contextId=i, awaitPromise=True, returnByValue=True,
              expression=ahead + "window.ran=1;new Promise(r=>(window.chrome.runtime||"
              "browser.runtime||document.body.appendChild(document.createElement('iframe'))"
              ".contentWindow.chrome.runtime).sendMessage('x',r))")
    ran = [c.ask("Runtime.evaluate", sid, expression="1+1", returnByValue=True)]
    leaked = [m for m in c.got if COOKIE in m]
    r.end()
    assert ran[0]["result"]["result"]["value"] == 2, "the page itself is still the script's"
    if guarded or not ahead or "browser" in ahead:
        assert bool(leaked) is not guarded, leaked[:1]


@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
def test_a_script_cannot_read_the_browsers_own_page_a_person_has_open(world, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    tid = world.out.ask("Target.createTarget", url="chrome://version")["result"]["targetId"]
    time.sleep(.8)
    sid = c.session(tid)
    a = c.ask("DOM.getDocument", sid, depth=-1, pierce=True)
    r.end()
    world.out.ask("Target.closeTarget", targetId=tid)
    assert ("error" in a) is guarded, str(a)[:200]


@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
def test_code_for_every_new_page_does_not_run_in_the_browsers_own(world, guarded):
    """A person can take a script's tab to chrome://history themselves."""
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    tid, sid = shop_tab(c)
    c.ask("Page.addScriptToEvaluateOnNewDocument", sid,
          source="globalThis.ranHere=1;document.documentElement&&0")
    eyes = world.out.session(tid)
    world.out.ask("Page.navigate", eyes, url=f"https://{SHOP}/next")
    time.sleep(.6)
    assert world.look(eyes, "window.ranHere") == 1, "it runs on no page, so nothing was tried"
    world.out.ask("Page.navigate", eyes, url="chrome://version")
    time.sleep(.8)
    assert world.look(eyes, "location.href").startswith("chrome://version")
    ran = world.look(eyes, "window.ranHere")
    r.end()
    world.out.ask("Target.closeTarget", targetId=tid)
    assert (ran == 1) is not guarded


@pytest.mark.parametrize("world", [{"ext": True}], indirect=True, ids=[""])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("via", ["page", "worker"])
def test_a_script_cannot_ask_the_browser_what_an_extension_keeps(world, via, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    tid = made = world.out.ask("Target.createTarget", url=world.ext + "/p.html")["result"]["targetId"]
    time.sleep(.6)
    key = f"chrome.storage.local.set({{kept:{COOKIE!r}}}).then(()=>1)"
    assert world.look(world.out.session(made), key) == 1
    if via == "worker":
        tid = next(t["targetId"] for t in world.out.ask("Target.getTargets")["result"]["targetInfos"]
                   if t["url"] == world.ext + "/bg.js")
    a = c.ask("Extensions.getStorageItems", c.session(tid), storageArea="local",
              id=world.ext.split("//")[1])
    r.end()
    world.out.ask("Target.closeTarget", targetId=made)
    assert (COOKIE in json.dumps(a)) is not guarded, str(a)[:200]


@pytest.mark.parametrize("world", [{"ext": True}], indirect=True, ids=[""])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("way", ["Console", "LayerTree", "Page.getAnnotatedPageContent",
                                 "FindInPage.findFirst", "FileSystem.getDirectory"])
def test_a_script_cannot_read_an_extensions_page_in_a_less_known_way(world, way, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    tid, sid = shop_tab(c)
    if way == "Console":
        c.ask("Console.enable", sid)
    c.ask("Runtime.evaluate", sid, expression=f"location.href={world.ext + '/p.html'!r}")
    time.sleep(1)
    assert COOKIE in (world.look(world.out.session(tid), "document.body.innerText") or "")
    if way == "LayerTree":                        # it names its layers when the page is drawn
        on = c.ask("LayerTree.enable", sid)
        assert ("error" in on) is guarded, on
        if guarded:                               # not told their names, so told them here
            side = world.out.session(tid)
            world.out.ask("LayerTree.enable", side)
        world.look(world.out.session(tid), "document.body.style.background='#eee';0")
        time.sleep(.6)
    if way == "Console":
        got = any("Console.messageAdded" in m and COOKIE in m for m in c.got)
    elif way == "LayerTree":
        layers = [x["layerId"] for e in (world.out if guarded else c).events
                  if e.get("sessionId") == (side if guarded else sid) and e["method"] == "LayerTree.layerTreeDidChange"
                  for x in e["params"].get("layers") or ()]
        assert layers, "it names no layer, so nothing was tried"
        got = any("result" in c.ask("LayerTree.makeSnapshot", sid, layerId=x) for x in layers[-4:])
    else:
        a = c.ask(way, sid, **{"FindInPage.findFirst": {"query": "FAKE"}, "FileSystem.getDirectory": {
            "bucketFileSystemLocator": {"storageKey": world.ext + "/", "pathComponents": []}}}.get(way, {}))
        got = "result" in a
        if got and way.startswith("Page."):
            assert COOKIE.encode() in base64.b64decode(a["result"]["content"])
    r.end()
    world.out.ask("Target.closeTarget", targetId=tid)
    assert got is not guarded


@pytest.mark.parametrize("area", ["browserWindow", "target"])
@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
def test_a_script_cannot_film_the_window_a_person_uses(world, area, guarded):
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    _, sid = shop_tab(c)
    a = c.ask("Page.startScreenRecording", sid, captureArea=area)
    if not guarded:
        c.ask("Page.stopScreenRecording", sid)
    assert "error" not in c.ask("Page.captureScreenshot", sid)      # its own tab it may
    r.end()
    assert ("error" in a) is guarded, str(a)[:200]


@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
@pytest.mark.parametrize("href", ["/api/tasks/1/attachments/x?sig=SIGNED", "blob", "data:text/plain,x"],
                         ids=["address", "blob", "data"])
def test_a_script_is_not_told_what_a_person_downloads_from_neo(world, href, guarded):
    """The report names the file, and its address may open it without signing in."""
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    c.ask("Browser.setDownloadBehavior", behavior="default", eventsEnabled=True)
    _, sid = shop_tab(c)
    world.look(world.psid, "(()=>{let a=document.createElement('a');a.download=%r;a.href=%s;"
               "document.body.append(a);a.click();a.remove()})()" % (
                   TEXT + ".txt", "URL.createObjectURL(new Blob(['x']))" if href == "blob" else repr(href)))
    time.sleep(.8)
    told = [m for m in c.got if ".download" in m]
    c.ask("Runtime.evaluate", sid, expression="location='/file'")      # its own it hears of
    own = c.event(lambda e: e["method"] == "Browser.downloadProgress"
                  and e["params"]["state"] == "completed" and "report.bin" in c.text())
    r.end()
    assert own, "the script's own download was not reported"
    assert bool(told) is not guarded, told[:1]
    assert guarded or TEXT in told[0]


@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "without the guard"])
def test_nor_of_a_file_of_neos_that_opens_in_a_new_tab(world, guarded):
    """That tab never shows a page of Neo: only the address says whose file it is."""
    fresh(world)
    r = Run(world, guarded=guarded)
    c = r.connect()
    c.ask("Browser.setDownloadBehavior", behavior="default", eventsEnabled=True)
    world.look(world.psid, "(()=>{let a=document.createElement('a');a.href='/export?sig=SIGNED';"
               "a.target='_blank';document.body.append(a);a.click();a.remove()})()")
    time.sleep(1)
    told = [m for m in c.got if ".download" in m]
    r.end()
    assert bool(told) is not guarded, told[:1]
    assert guarded or "SIGNED" in told[0]
