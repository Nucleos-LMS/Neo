"""The server's browser and the line to a paired computer (neo/domain/browser_door.py).

Only loopback is used. What a real Chromium does with the door is not shown here.
"""
from __future__ import annotations

import base64
import http.server
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import net_reach, turn_send  # noqa: E402
from neo.domain import app_egress_proxy as proxy  # noqa: E402
from neo.domain import browser_door as D  # noqa: E402


@pytest.fixture(autouse=True)
def not_a_turn(monkeypatch):
    monkeypatch.setattr(turn_send, "in_turn", lambda *a, **k: False)
    monkeypatch.delenv("NEO_TURN_INNER_ALLOW", raising=False)


@pytest.fixture
def web():
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, dict(self.headers)))
            to = self.path.partition("?")[2]
            self.send_response(302 if to else 200)
            if to:
                self.send_header("Location", to)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], hits
    srv.shutdown()
    srv.server_close()


def _ask(kw, line, user=None, word=None, extra=""):
    """One request to the door; the first line of its answer."""
    host, port = kw["proxy"]["server"].removeprefix("http://").split(":")
    u = kw["proxy"]["username"] if user is None else user
    w = kw["proxy"]["password"] if word is None else word
    auth = f"Proxy-Authorization: Basic {base64.b64encode(f'{u}:{w}'.encode()).decode()}\r\n" if u else ""
    with socket.create_connection((host, int(port)), 5) as s:
        s.sendall(f"{line} HTTP/1.1\r\nHost: x\r\n{auth}{extra}\r\n".encode())
        return int(s.makefile("rb").readline().split()[1])


def test_the_browser_gets_a_door_and_keeps_its_arguments():
    kw = D.launch(headless=True, args=["--no-sandbox"])
    assert kw["headless"] is True and kw["args"][0] == "--no-sandbox"
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in kw["args"]
    assert kw["proxy"]["server"].startswith("http://127.0.0.1:")
    assert D.launch()["proxy"]["password"] != kw["proxy"]["password"]


def test_a_turn_starts_its_browser_as_before(monkeypatch):
    """Its account has the firewall, which would refuse the door as well."""
    monkeypatch.setattr(turn_send, "in_turn", lambda *a, **k: True)
    assert D.launch(headless=True) == {"headless": True}
    assert D.device_ws("ws://computer.example/devtools") == "ws://computer.example/devtools"


def test_inner_addresses_are_refused_and_not_reached(web):
    port, hits = web
    kw = D.launch()
    for host in ("127.0.0.1", "localhost", "[::1]", "[::ffff:127.0.0.1]", "2130706433", "169.254.169.254"):
        assert _ask(kw, f"CONNECT {host}:{port}") == 403, host
        assert _ask(kw, f"GET http://{host}:{port}/x") == 403, host
    assert hits == []


def test_no_ticket_no_way_out(web):
    port, hits = web
    kw = D.launch(lambda h, ip, p: True)
    assert _ask(kw, f"CONNECT 127.0.0.1:{port}", user="") == 407
    assert _ask(kw, f"CONNECT 127.0.0.1:{port}", word="wrong") == 407
    assert _ask(kw, f"GET http://127.0.0.1:{port}/x", user="nobody") == 407
    assert _ask(kw, f"GET http://127.0.0.1:{port}/x", user="", extra="Proxy-Authorization: Basic %%%\r\n") == 407
    assert hits == []
    assert _ask(kw, f"GET http://127.0.0.1:{port}/x") == 200


def test_the_ticket_is_not_passed_on(web):
    port, hits = web
    _ask(D.launch(lambda *a: True), f"GET http://127.0.0.1:{port}/x")
    assert "proxy-authorization" not in {k.lower() for k in hits[0][1]}


def test_a_second_request_does_not_ride_on_the_first(web):
    """The next request on the same connection is read by the door, not carried on
    unread to the first site with the ticket in it."""
    first, second = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler), web
    got = []

    def slow():
        c, _ = first.socket.accept()
        with c:
            c.settimeout(3)
            got.append(c.recv(65536))
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")   # and stays open
            try:
                got.append(c.recv(65536))
            except OSError:
                got.append(b"")
    t = threading.Thread(target=slow, daemon=True)
    t.start()
    kw = D.launch(lambda *a: True)
    host, port = kw["proxy"]["server"].removeprefix("http://").split(":")
    word = f"{kw['proxy']['username']}:{kw['proxy']['password']}"
    ask = ("GET http://127.0.0.1:%d/x HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic "
           + base64.b64encode(word.encode()).decode() + "\r\n\r\n")
    with socket.create_connection((host, int(port)), 5) as s:
        s.sendall((ask % first.server_address[1]).encode())
        assert s.recv(65536).endswith(b"ok")
        s.sendall((ask % second[0]).encode())
        t.join(5)
        s.settimeout(5)
        try:
            s.recv(65536)
        except OSError:
            pass
    first.server_close()
    assert b"GET /x" in got[0] and got[1] == b""
    assert not any(b"Proxy-Authorization" in g for g in got)


def test_a_judge_is_asked_with_the_address_and_cannot_open_metadata():
    seen = []
    kw = D.launch(lambda h, ip, p: seen.append((h, ip, p)) or True)
    assert _ask(kw, "CONNECT 169.254.169.254:80") == 403 and seen == []
    with socket.socket() as s:          # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert _ask(kw, f"CONNECT 127.0.0.1:{port}") == 502
    assert seen == [("127.0.0.1", "127.0.0.1", port)]


def test_the_panes_judge(monkeypatch):
    from neo.web.routes import browser_session as bs
    monkeypatch.setenv("NEO_PANE_INTERNAL_HOSTS", "wiki.corp")
    assert bs._pane_may_dial("wiki.corp", "10.0.0.5", 443)
    assert bs._pane_may_dial("example.com", "93.184.216.34", 443)
    for ip in ("10.0.0.5", "127.0.0.1", "64:ff9b::a00:1", "::7f00:1"):
        assert not bs._pane_may_dial("example.com", ip, 443), ip


# ---------------------------------------------------------------- a paired computer

def test_a_computer_that_did_not_answer_is_not_asked_by_its_web_address():
    for bad in (None, "", "http://computer.example"):
        with pytest.raises(ConnectionError):
            D.device_ws(bad)


def test_neos_own_relay_is_used_as_it_is():
    assert D.device_ws("ws://127.0.0.1:9999/devtools/browser/a") == "ws://127.0.0.1:9999/devtools/browser/a"
    assert D.device_sock("ws://127.0.0.1:9999/x") is None


def test_a_computers_name_that_points_inside_is_refused(web, monkeypatch):
    port, hits = web
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, *a, **k: real(
        "127.0.0.1" if h == "computer.example" else h, *a, **k))
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{port}")     # not for computers
    with pytest.raises(net_reach.Refused):
        D.device_sock(f"ws://computer.example:{port}/x")
    with pytest.raises(urllib.error.URLError):
        D.device_get(urllib.request.Request(f"http://computer.example:{port}/json"), 5)
    url = D.device_ws(f"ws://computer.example:{port}/devtools")
    assert url.startswith("ws://127.0.0.1:") and str(port) not in url
    try:
        D.device_get(urllib.request.Request(url.replace("ws:", "http:")), 5).read()
    except OSError:
        pass
    assert hits == []


def test_a_computers_answer_cannot_send_neo_elsewhere(web):
    port, hits = web
    with pytest.raises(urllib.error.HTTPError) as e:
        D.device_get(urllib.request.Request(f"http://127.0.0.1:{port}/json?http://127.0.0.1:{port}/b"), 5)
    assert e.value.code == 302 and len(hits) == 1


def test_a_path_that_would_name_another_host(monkeypatch):
    import io
    import json

    from neo.domain import social_browser as sb
    for ws, ok in (("ws://x/devtools/browser/1", True), ("ws:.evil.example/x", False)):
        monkeypatch.setattr(D, "device_get", lambda *a, _w=ws, **k: io.BytesIO(
            json.dumps({"webSocketDebuggerUrl": _w}).encode()))
        assert (sb._bridge_ws_endpoint("https://computer.example") is not None) is ok


# ---------------------------------------------------------------- the apps' own proxy

def test_an_old_sidecar_without_the_shared_file_still_refuses(monkeypatch):
    """Its unit lists the files it can see; until it is written again there is one."""
    monkeypatch.setattr(proxy, "net_reach", None)
    for ip in ("10.0.0.5", "169.254.169.254", "::ffff:127.0.0.1", "224.0.0.1", "x"):
        assert not proxy._is_public(ip)
    assert proxy._is_public("93.184.216.34")


@pytest.mark.parametrize("ip", ["64:ff9b::a9fe:a9fe", "::7f00:1", "::ffff:0:7f00:1", "fec0::1",
                                "168.63.129.16"])
def test_the_forms_the_old_check_let_through(ip):
    assert not proxy._is_public(ip)


def test_the_sidecar_runs_with_the_two_files_alone(tmp_path):
    import shutil
    import subprocess
    shutil.copy(ROOT / "neo/domain/app_egress_proxy.py", tmp_path / "p.py")
    shutil.copy(ROOT / "neo/core/net_reach.py", tmp_path)
    r = subprocess.run([sys.executable, "-c", "import p; print(p.net_reach.__name__, p._is_public('::7f00:1'))"],
                       cwd=tmp_path, capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin"})
    assert r.stdout.split() == ["net_reach", "False"], r.stderr


# ---------------------------------------------------------------- one request, read to its end

def _raw(kw, *parts, auth=True, wait=2):
    """Send the parts on one connection; everything that comes back until the door closes it."""
    host, port = kw["proxy"]["server"].removeprefix("http://").split(":")
    word = base64.b64encode(f"{kw['proxy']['username']}:{kw['proxy']['password']}".encode()).decode()
    with socket.create_connection((host, int(port)), wait) as s:
        for i, p in enumerate(parts):
            time.sleep(0.2 if i else 0)
            s.sendall(p.replace("AUTH", f"Proxy-Authorization: Basic {word}" if auth else "X: y").encode())
        got = b""
        try:
            while chunk := s.recv(65536):
                got += chunk
        except TimeoutError:
            got += b"<still open>"
        except ConnectionResetError:
            pass
        return got


@pytest.mark.parametrize("length", ["-1", "+3", "3, 3", "0x3", "3_0", " ", "٣".encode().decode("latin-1")])
def test_a_length_that_is_not_a_plain_number_is_refused(web, length):
    port, hits = web
    got = _raw(D.launch(lambda *a: True), f"POST http://127.0.0.1:{port}/x HTTP/1.1\r\nAUTH\r\n"
               f"Content-Length: {length}\r\n\r\nabc")
    assert got.startswith(b"HTTP/1.1 400") and got.count(b"HTTP/1.1") == 1 and hits == []
    assert b"<still open>" not in got


def test_two_lengths_are_refused(web):
    port, hits = web
    got = _raw(D.launch(lambda *a: True), f"POST http://127.0.0.1:{port}/x HTTP/1.1\r\nAUTH\r\n"
               "Content-Length: 3\r\nContent-Length: 30\r\n\r\nabc")
    assert got.startswith(b"HTTP/1.1 400") and hits == []


@pytest.mark.parametrize("line", ["Transfer-Encoding:\r\nTransfer-Encoding: chunked", "Transfer-Encoding:",
                                  "Content-Length : 3", "Content-Length: 3\r\nTransfer-Encoding : chunked",
                                  "Content-Type: multipart/form-data; boundary=b\r\nContent-Length : 3"])
def test_an_unclear_end_is_refused(web, line):
    port, hits = web
    got = _raw(D.launch(lambda *a: True), f"POST http://127.0.0.1:{port}/x HTTP/1.1\r\nAUTH\r\n{line}\r\n\r\nabc")
    assert got.startswith((b"HTTP/1.1 400", b"HTTP/1.1 411")) and hits == [] and b"<still open>" not in got


@pytest.mark.parametrize("kind", ["multipart/form-data; boundary=b", "multipart/form-data"])
def test_a_file_upload_goes_through(web, kind):
    port, hits = web
    body = '--b\r\nContent-Disposition: form-data; name="f"; filename="a.txt"\r\n\r\nabc\r\n--b--\r\n'
    got = _raw(D.launch(lambda *a: True), f"POST http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: x\r\nAUTH\r\n"
               f"Content-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n{body}")
    assert len(hits) == 1 and b" 200 OK" in got.split(b"\r\n", 1)[0]


@pytest.mark.parametrize("line, auth, code", [
    ("POST http://10.0.0.5/x", True, b"403"), ("POST http://93.184.216.34/x", False, b"407"),
    ("CONNECT 10.0.0.5:443", True, b"403"), ("CONNECT 93.184.216.34:443", False, b"407")])
def test_the_body_of_a_refused_request_is_not_read_as_the_next_one(web, line, auth, code):
    port, hits = web
    inner = f"GET http://127.0.0.1:{port}/smuggled HTTP/1.1\r\nHost: x\r\n\r\n"
    got = _raw(D.launch(), f"{line} HTTP/1.1\r\nAUTH\r\nContent-Length: {len(inner)}\r\n\r\n{inner}", auth=auth)
    assert got.startswith(b"HTTP/1.1 " + code) and got.count(b"HTTP/1.1 ") == 1
    assert b"<still open>" not in got


def test_a_browser_asked_for_its_ticket_may_show_it_on_the_same_line(web):
    port, hits = web
    kw = D.launch(lambda *a: True)
    got = _raw(kw, f"GET http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: x\r\n\r\n",
               f"GET http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: x\r\nAUTH\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 407") and b"200 OK" in got and len(hits) == 1


@pytest.fixture
def sink():
    """Takes one request and counts it."""
    srv = socket.create_server(("127.0.0.1", 0))
    got = {"n": 0}

    def run():
        try:
            c, _ = srv.accept()
        except OSError:
            return
        with c:
            c.settimeout(5)
            try:
                while b := c.recv(65536):
                    got["n"] += len(b)
            except OSError:
                pass
    threading.Thread(target=run, daemon=True).start()
    yield srv.getsockname()[1], got
    srv.close()


def test_a_body_is_passed_on_as_it_comes_and_not_kept_in_memory(sink):
    port, got = sink
    kw = D.launch(lambda *a: True)
    host, dport = kw["proxy"]["server"].removeprefix("http://").split(":")
    word = base64.b64encode(f"{kw['proxy']['username']}:{kw['proxy']['password']}".encode()).decode()
    with socket.create_connection((host, int(dport)), 5) as s:
        s.sendall((f"POST http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic {word}\r\n"
                   f"Content-Length: {1 << 40}\r\n\r\n").encode() + b"a" * 300_000)
        for _ in range(50):
            if got["n"] > 300_000:
                break
            time.sleep(0.1)
        assert got["n"] > 300_000           # a terabyte was promised and has not come


def test_after_a_tunnel_nothing_more_is_read(web):
    port, hits = web
    far = socket.create_server(("127.0.0.1", 0))

    def run():
        c, _ = far.accept()
        c.recv(100)
        c.close()
    threading.Thread(target=run, daemon=True).start()
    try:
        got = _raw(D.launch(lambda *a: True), f"CONNECT 127.0.0.1:{far.getsockname()[1]} HTTP/1.1\r\nAUTH\r\n\r\n",
                   "x")
    finally:
        far.close()
    assert got.startswith(b"HTTP/1.1 200") and b"<still open>" not in got


def test_an_answer_before_the_whole_body_still_arrives():
    """A server that refuses an upload says so and hangs up."""
    far = socket.create_server(("127.0.0.1", 0))

    def run():
        c, _ = far.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 413 Too Large\r\nContent-Length: 0\r\n\r\n")
        c.shutdown(socket.SHUT_WR)
        while c.recv(65536):
            pass
        c.close()
    threading.Thread(target=run, daemon=True).start()
    try:
        got = _raw(D.launch(lambda *a: True), f"POST http://127.0.0.1:{far.getsockname()[1]}/x HTTP/1.1\r\nAUTH\r\n"
                   "Content-Length: 200000\r\n\r\n" + "a" * 200_000)
    finally:
        far.close()
    assert got.startswith(b"HTTP/1.1 413")
