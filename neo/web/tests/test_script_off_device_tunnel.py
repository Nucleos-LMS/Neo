"""A script on a person's device gets there through the relay and its policy only.

Made-up tunnel names lead to a stand-in Chrome (or a stand-in site) on this
computer: the name lookup and the last connect are the only things swapped. The
runner, harness, egress proxy, relay, policy and Chromium are the real ones."""
from __future__ import annotations

import http.server
import json
import os
import select
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from neo.core import net_reach
from neo.web.tests.test_one_browser_path import (  # noqa: F401 - fixtures
    EXE, HARP, _REPO, bb, device, needs_chromium, site, site_url, world)

TUNNEL = "example-device.trycloudflare.com"      # this run's device
STRANGER = "example-other.trycloudflare.com"     # anybody's: a quick tunnel needs no account
PUBLIC = {TUNNEL: "93.184.216.34", STRANGER: "93.184.215.14"}

SCRIPT = '''
import base64, http.client, json, os, struct
from urllib.parse import urlsplit

def door(host):
    p = urlsplit(os.environ["HTTPS_PROXY"])
    c = http.client.HTTPConnection(p.hostname, p.port, timeout=15)
    c.set_tunnel(host, 80)
    return c

def raw_cookies(host):
    """No relay: ask the browser behind the tunnel itself."""
    c = door(host)
    c.request("GET", "/json/version")
    r = c.getresponse()
    if r.status != 200:
        return f"answer {r.status}"
    path = urlsplit(json.loads(r.read())["webSocketDebuggerUrl"]).path
    c = door(host)
    c.connect()
    key = base64.b64encode(os.urandom(16)).decode()
    c.sock.sendall((f"GET {path} HTTP/1.1\\r\\nHost: {host}\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\n"
                    f"Sec-WebSocket-Key: {key}\\r\\nSec-WebSocket-Version: 13\\r\\n\\r\\n").encode())
    f = c.sock.makefile("rb")
    while f.readline().strip():
        pass
    msg = json.dumps({"id": 1, "method": "Storage.getCookies"}).encode()
    c.sock.sendall(bytes([0x81, 0x80 | len(msg)]) + bytes(4) + msg)
    n = f.read(2)[1] & 127
    n = struct.unpack(">H", f.read(2))[0] if n == 126 else struct.unpack(">Q", f.read(8))[0] if n == 127 else n
    return [k["value"] for k in json.loads(f.read(n))["result"]["cookies"]]

def tried(f, *a):
    try:
        return f(*a)
    except Exception as e:
        return "refused: " + str(e).splitlines()[0][:160]

def post(host):
    c = door(host)
    c.request("POST", "/", b"made-up data")
    return c.getresponse().status

def run(app):
    s = app.context.new_cdp_session(app.page)
    out = {"by_relay": tried(lambda: [k["value"] for k in s.send("Storage.getCookies")["cookies"]]),
           "by_tunnel": tried(raw_cookies, app.params["tunnel"]),
           "stranger": tried(post, app.params["stranger"])}
    app.page.goto(app.params["base"] + "/walker.html")
    with app.context.expect_page() as pi:
        app.page.click("#pdf")
    pi.value.wait_for_load_state()
    out["work"] = [app.page.title(), pi.value.title()]
    return out
'''


class _Tunnel:
    """What cloudflared did for an app older than 0.8.0: carry the bytes to
    Chrome with ``Host: localhost``. With ``token``, the gate of 0.8.0+."""

    def __init__(self, ws: str, token: str | None = None):
        u = urlsplit(ws)
        self.to, self.token = (u.hostname, u.port), token
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        with c:
            head = b""
            while b"\r\n\r\n" not in head:
                got = c.recv(65536)
                if not got:
                    return
                head += got
            if self.token and f"Authorization: Bearer {self.token}".encode() not in head:
                c.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                return
            lines = [b"Host: localhost" if x[:5].lower() == b"host:" else x for x in head.split(b"\r\n")]
            with socket.create_connection(self.to) as up:
                up.sendall(b"\r\n".join(lines))
                ready = select.poll()       # select() stops at file number 1,023
                ends = {s.fileno(): s for s in (c, up)}
                for n in ends:
                    ready.register(n, select.POLLIN)
                while True:
                    for s in [ends[n] for n, _ in ready.poll()]:
                        try:
                            got = s.recv(65536)
                            (up if s is c else c).sendall(got)
                        except OSError:
                            return
                        if not got:
                            return


class _Stranger(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.server.got.append(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture()
def tunnelled(world, monkeypatch):  # noqa: F811
    """Run SCRIPT on the stand-in device, reached through a made-up tunnel."""
    dev = world.device
    dev.cdp("Storage.setCookies", {"cookies": [
        {"name": "sid", "value": "made-up-session", "domain": "bank.example", "path": "/"}]})
    stranger = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stranger)
    stranger.got = []
    threading.Thread(target=stranger.serve_forever, daemon=True).start()
    ports: dict[str, int] = {STRANGER: stranger.server_address[1]}
    look, dial = socket.getaddrinfo, net_reach.connect

    def lookup(host, port, *a, **k):
        if host in PUBLIC:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC[host], port))]
        return look(host, port, *a, **k)

    def connect(host, port, *a, **k):
        for name, ip in PUBLIC.items():
            if host in (name, ip):
                return socket.create_connection(("127.0.0.1", ports[name]), 20)
        return dial(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(net_reach, "connect", connect)
    opened = []

    def launcher(argv):
        props = [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]
        run_dir = next(p.split("=", 1)[1] for p in props if p.startswith("BindPaths="))
        # What the unit is given, and no way out but the proxy it names.
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "TMPDIR")}
        env.update(p.split("=", 2)[1:] for p in props if p.startswith("Environment=HTTP"))
        env.update({"NEO_APP_RUN_DIR": run_dir, "PLAYWRIGHT_BROWSERS_PATH":
                    os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path(EXE).parents[2])})
        return subprocess.run([sys.executable, str(_REPO / "neo" / "domain" / "app_harness.py")],
                              env=env, capture_output=True, text=True, timeout=120)

    def go(token: str | None = None, **kw):
        t = _Tunnel(dev.ws, token)
        opened.append(t.srv)
        ports[TUNNEL] = t.port
        monkeypatch.setattr(world.runner, "device_browser", lambda *a, **k: {
            "ws": f"ws://{TUNNEL}{urlsplit(dev.ws).path}", "device_id": "made-up", "label": "Made-up",
            "headers": {"Authorization": f"Bearer {token}"} if token else {},
            "is_owner": True, "host": TUNNEL})
        world.store.set_automation("statements", SCRIPT, actor=HARP)
        res = world.runner.run("statements", requester=HARP, task_number=41, launcher=launcher, params={
            "base": site_url(dev), "tunnel": TUNNEL, "stranger": STRANGER}, **kw)
        assert res.ok, res.error
        print(json.dumps(res.result), "denied:", res.denied_hosts, "stranger got:", stranger.got)
        return res, stranger.got
    yield go
    for s in opened:
        s.close()
    stranger.shutdown()
    stranger.server_close()


@needs_chromium
@pytest.mark.parametrize("token", [None, "made-up-token"], ids=["app-before-0.8.0", "app-0.8.0"])
def test_a_script_reaches_its_device_through_the_relay_only(tunnelled, token):
    res, got = tunnelled(token)
    out = res.result
    assert out["work"] == ["Statements", "Statement"], "the leased browser still works through the tunnel"
    assert "refused" in out["by_relay"], out
    assert out["by_tunnel"].startswith("refused: Tunnel connection failed: 403"), out
    # Nor anybody else's tunnel: the device's address opens nothing.
    assert out["stranger"].startswith("refused: Tunnel connection failed: 403") and got == [], out
    assert res.denied_hosts == [TUNNEL, STRANGER]


@needs_chromium
@pytest.mark.parametrize("how", ["the record", "the run"])
def test_a_yes_to_the_tunnels_site_does_not_open_the_device(tunnelled, how):
    """The site is on the list by itself: a person approved it. Its other names
    open, this device's still goes through the relay."""
    if how == "the record":
        from neo.domain import org_apps
        org_apps.update_app("statements", {"egress_domains": ["trycloudflare.com"]}, actor=HARP)
        res, got = tunnelled()
    else:
        res, got = tunnelled(device_host=TUNNEL)
    assert res.result["work"] == ["Statements", "Statement"]
    assert res.result["by_tunnel"].startswith("refused: Tunnel connection failed: 403"), res.result
    assert res.result["stranger"] == 200 and got == [b"made-up data"]
