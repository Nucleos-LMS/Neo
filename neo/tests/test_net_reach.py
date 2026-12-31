"""Neo itself opens only the internet (neo/core/net_reach.py).

Nothing here leaves the machine: names are answered by a table, and the only sockets
opened are to listeners of the test on loopback.
"""
from __future__ import annotations

import http.server
import json
import re
import socket
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import turn_firewall as F  # noqa: E402

from neo.core import net_reach as N  # noqa: E402

INNER = """127.0.0.1 127.8.9.1 0.0.0.0 10.0.0.5 172.16.0.1 192.168.1.1 100.64.0.1 198.18.0.1
192.0.0.8 224.0.0.1 240.0.0.1 255.255.255.255 ::1 :: fd00::1 fec0::1 ff02::1 ::ffff:10.0.0.1
::7f00:1 ::ffff:0:7f00:1 64:ff9b::a00:1 64:ff9b::7f00:1 64:ff9b:1::1 2002:a00:1:: 2001:0:1::
203.0.113.7 2001:db8::1 localhost""".split()
META = """169.254.169.254 169.254.170.2 168.63.129.16 100.100.100.200 192.0.0.192 fe80::1
fe80::1%eth0 fd00:ec2::254 fd20:ce::254 fd00:c1::a9fe:a9fe ::ffff:169.254.169.254
64:ff9b::a9fe:a9fe 64:ff9b::a83f:8110""".split()
OUTER = ["8.8.8.8", "93.184.216.34", "2606:4700::6810:84e5", "64:ff9b::808:808", "::ffff:8.8.8.8"]


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    monkeypatch.delenv("NEO_TURN_INNER_ALLOW", raising=False)
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(N, "own_nets6", lambda *a: ())


@pytest.fixture
def dns(monkeypatch):
    """names -> a list of answers, or a list of such lists, one per look-up."""
    table, asked = {}, []
    real = socket.getaddrinfo

    def gai(host, port, *a, **kw):
        if host not in table:
            if host[:1].isdigit() or ":" in host:
                return real(host, port, *a, **kw)
            raise socket.gaierror("no such host")
        asked.append(host)
        ips = table[host]
        if ips and isinstance(ips[0], list):
            ips = ips.pop(0) if len(ips) > 1 else ips[0]
        return [(socket.AF_INET6 if ":" in i else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (i, port)) for i in ips]
    monkeypatch.setattr(socket, "getaddrinfo", gai)
    return table, asked


@pytest.fixture
def web():
    """A listener on loopback: /to?<address> redirects there."""
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            to = self.path.partition("?")[2] if self.path.startswith("/to?") else ""
            self.send_response(302 if to else 200)
            if to:
                self.send_header("Location", to)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        do_POST = do_GET

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], hits
    srv.shutdown()
    srv.server_close()


# ---------------------------------------------------------------- addresses

@pytest.mark.parametrize("ip", INNER + META)
def test_inner_addresses(ip):
    assert N.is_inner(ip) and not N.may_dial(ip, 443)


@pytest.mark.parametrize("ip", META)
def test_metadata_is_never_opened(ip):
    everything = [(net, None) for net in N._INNER + N._META]
    assert N.is_metadata(ip) and not N.may_dial(ip, 80, everything)


@pytest.mark.parametrize("ip", OUTER)
def test_the_internet_is_open(ip):
    assert not N.is_inner(ip) and N.may_dial(ip, 443)


def test_the_lists_are_the_firewalls():
    for name in ("METADATA4", "METADATA6", "INNER4", "INNER6"):
        assert getattr(N, name) == getattr(F, name), name


@pytest.mark.parametrize("text", [
    "", "10.0.0.5", "10.0.0.5:5432, 192.168.1.0/24", "127.0.0.1", "127.0.0.1:8080", "[::1]:80",
    "[fd00::5]:443 fd00::/64", "169.254.169.254:80", "168.63.129.16", "8.8.8.8", "10.0.0.0/7",
    "10.0.0.5:0", "10.0.0.5:70000", "nonsense", "0.0.0.0/0", "::/0", "[fd00:ec2::254]:80",
    "2002:a00:1::", "[::ffff:10.0.0.1]:80"])
def test_the_setting_is_read_as_the_firewall_reads_it(text):
    mine, theirs = N.parse_allow(text), F.parse_allow(text)
    assert [(str(n), p) for n, p in mine[0]] == [(str(x[0]), x[1]) for x in theirs[0]]
    assert len(mine[1]) == len(theirs[1])


@pytest.mark.parametrize("text", ["", "203.0.113.0/24 2001:db8:7::/48", "8.0.0.0/7", "office,203.0.113.9", "::/0"])
def test_the_named_networks_are_read_as_the_firewall_reads_them(text):
    assert N.inner_nets(text) == F.inner_nets(text)


def test_an_offices_public_addresses_count_as_inner_once_named(monkeypatch):
    inside = ("8.8.4.4", "2606:4700::1", "::ffff:8.8.4.4", "64:ff9b::808:404")
    assert not any(N.is_inner(ip) for ip in inside)
    monkeypatch.setenv("NEO_INNER_NETS", "8.8.4.0/24,2606:4700::/32")
    assert all(N.is_inner(ip) for ip in inside) and not N.is_inner("8.8.8.8")
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", "8.8.4.4:443")
    assert [(str(n), p) for n, p in N.admin_allow()] == [("8.8.4.4/32", 443)]


# ---------------------------------------------------------------- names

def test_a_name_with_one_inner_answer_is_refused(dns):
    dns[0]["mixed.example"] = ["93.184.216.34", "10.0.0.5"]
    with pytest.raises(N.Refused):
        N.connect("mixed.example", 443)


def test_the_address_judged_is_the_address_dialled(dns, monkeypatch):
    """A second look-up with another answer changes nothing: there is none."""
    dns[0]["rebind.example"] = [["93.184.216.34"], ["127.0.0.1"]]
    dialled = []
    monkeypatch.setattr(socket, "create_connection",
                        lambda a, *r, **k: dialled.append(a) or (_ for _ in ()).throw(OSError("stop")))
    with pytest.raises(OSError):
        N.connect("rebind.example", 443)
    assert dialled == [("93.184.216.34", 443)] and dns[1] == ["rebind.example"]


@pytest.mark.parametrize("host", ["2130706433", "0x7f.1", "127.1", "0177.0.0.1", "[::1]",
                                  "[::ffff:127.0.0.1]"])
def test_other_ways_to_write_loopback(web, host):
    with pytest.raises((N.Refused, urllib.error.URLError)):
        N.urlopen(f"http://{host}:{web[0]}/x", timeout=5)
    assert web[1] == []


@pytest.mark.parametrize("host", ["127.0.0.%31", "%6cocalhost", "%5B::1%5D"])
def test_a_percent_encoded_host_is_judged_as_it_is_dialled(web, monkeypatch, host):
    port, hits = web
    url = f"http://{host}:{port}/x"
    with pytest.raises((N.Refused, urllib.error.URLError)):
        N.urlopen(url, timeout=5)
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{port}")
    with pytest.raises(urllib.error.URLError):      # as a redirect, to metadata
        N.urlopen(f"http://127.0.0.1:{port}/to?http://169.254.169.%32%35%34/", timeout=5)
    monkeypatch.delenv("NEO_TURN_INNER_ALLOW")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("no_proxy", "")
    with pytest.raises(urllib.error.URLError):
        N.urlopen(url, timeout=5)
    assert [h for h in hits if not h.startswith("/to?")] == []
    assert not N.host_ok(host, port)


def test_a_stored_address_has_no_percent_in_its_host():
    from neo.domain.org_apps import _url_problem
    assert _url_problem("https://169.254.169.%32%35%34/x", "address")
    assert not _url_problem("https://api.example.com/a%20b", "address")


def test_a_name_nobody_knows_may_be_stored_and_not_opened(dns):
    assert N.host_ok("later.example", 443)
    with pytest.raises(OSError):
        N.connect("later.example", 443)


@pytest.mark.parametrize("h", ["localhost", "LOCALHOST.", "a.localhost", "db.internal", "nas.local",
                               "x.lan", "y.home.arpa", ""])
def test_names_of_inner_computers(h):
    assert N.inner_name(h) and not N.host_ok(h, 443)


# ---------------------------------------------------------------- requests

def test_a_redirect_is_judged_again(web, monkeypatch):
    port, hits = web
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{port}")
    assert N.urlopen(f"http://127.0.0.1:{port}/a", timeout=5).read() == b"ok"
    other = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    try:
        for to in (f"http://127.0.0.1:{other.server_address[1]}/", "http://169.254.169.254/latest",
                   "http://[64:ff9b::a9fe:a9fe]/"):
            with pytest.raises(urllib.error.URLError) as e:
                N.urlopen(f"http://127.0.0.1:{port}/to?{to}", timeout=5)
            assert isinstance(e.value.reason, N.Refused), to
    finally:
        other.server_close()


def test_a_redirect_to_another_place_does_not_take_the_key_along(web, monkeypatch):
    port, _ = web
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    far = other.server_address[1]
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{port} 127.0.0.1:{far}")
    try:
        def go(first, to):
            req = N.urllib.request.Request(f"http://127.0.0.1:{first}{to}", headers={
                "Authorization": "Bearer k", "X-Api-Key": "k", "Cookie": "k", "Accept": "a/b"})
            N.urlopen(req, timeout=5).read()
        go(port, f"/to?http://127.0.0.1:{far}/x")
        assert seen[-1]["accept"] == "a/b"
        assert not {"authorization", "x-api-key", "cookie"} & set(seen[-1])
        go(far, "/x")                       # asked directly it does get them
        assert seen[-1]["x-api-key"] == "k"
    finally:
        other.shutdown()
        other.server_close()


@pytest.mark.parametrize("to, kept", [
    ("https://api.example/b", True), ("https://API.example:443/b", True), ("/b", True),
    ("http://api.example/b", False), ("https://api.example:444/b", False), ("https://x.api.example/b", False)])
def test_what_counts_as_the_same_place(to, kept):
    req = N.urllib.request.Request("https://api.example/a", headers={"X-Api-Key": "k", "Accept": "a"})
    new = N._Redirect().redirect_request(req, None, 302, "", {}, N.urllib.parse.urljoin(req.full_url, to))
    assert ("X-api-key" in new.headers) is kept and new.headers["Accept"] == "a"


@pytest.mark.parametrize("url", ["file:///etc/hostname", "ftp://127.0.0.1/x", "data:,x"])
def test_only_web_addresses(url):
    with pytest.raises(urllib.error.URLError):
        N.urlopen(url, timeout=5)


def test_the_setting_opens_one_port_and_never_metadata(web, monkeypatch):
    port, _ = web
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{port} 169.254.169.254:80")
    N.connect("127.0.0.1", port, 5).close()
    for host, p in (("127.0.0.1", port + 1), ("169.254.169.254", 80)):
        with pytest.raises(N.Refused):
            N.connect(host, p, 5)
    with pytest.raises(N.Refused):          # strict callers do not take the setting
        N.connect("127.0.0.1", port, 5, allow=())


def test_through_a_proxy_of_the_settings_the_address_asked_for_is_judged(web, monkeypatch):
    port, hits = web
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("no_proxy", "")
    with pytest.raises(urllib.error.URLError):
        N.urlopen("http://10.0.0.5/x", timeout=5)
    assert hits == []


@pytest.mark.parametrize("host", ["pub.example%23@169.254.169.254", "pub.example%2F@169.254.169.254",
                                  "pub.example%3F@169.254.169.254", "127.0.0.1\\.pub.example",
                                  "127.0.0.1\\@pub.example", "me@pub.example", "pub.example%40x"])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_host_a_proxy_could_read_differently_is_not_sent_to_it(dns, web, monkeypatch, scheme, host):
    port, hits = web
    dns[0]["pub.example"] = ["93.184.216.34"]
    dns[0]["127.0.0.1\\.pub.example"] = ["93.184.216.34"]
    monkeypatch.setenv(f"{scheme}_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("no_proxy", "")
    tried = []
    monkeypatch.setattr(N.http.client.HTTPConnection, "connect", lambda self: tried.append(self.host))
    with pytest.raises(urllib.error.URLError) as e:
        N.urlopen(f"{scheme}://{host}/x", timeout=5)
    assert isinstance(e.value.reason, N.Refused) and tried == [] and hits == []


@pytest.mark.parametrize("h", ["010.0.0.1", "0177.0.0.1", "127.1", "0x7f.1", "2130706433", "0x7f000001",
                               "1.2.3.4.", "x.example.08", "93.184.216.034"])
def test_a_number_that_is_not_a_plain_address_is_refused(h, dns):
    """Read as octal by one client and as decimal by the next."""
    dns[0][h] = ["93.184.216.34"]
    assert not N.host_ok(h, 443)


@pytest.mark.parametrize("h", ["93.184.216.34", "2606:4700::1111", "[2606:4700::1111]", "a1.example", "1.example"])
def test_a_plain_address_is_still_taken(h):
    assert N.host_ok(h, 443)


def test_a_backslash_in_a_host_is_not_stored():
    from neo.domain.org_apps import _url_problem
    assert not N.host_ok("169.254.169.254\\.pub.example", 443)
    assert _url_problem("https://169.254.169.254\\.pub.example/x", "address")


def test_requests_session(web, monkeypatch):
    pytest.importorskip("requests")
    port, hits = web
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")     # would dial for it
    with pytest.raises(Exception) as e:
        N.requests_session(allow=()).get(f"http://127.0.0.1:{port}/x", timeout=5)
    assert "inner network" in str(e.value) and hits == []
    good = N.parse_allow(f"127.0.0.1:{port}")[0]
    assert N.requests_session(allow=good).get(f"http://127.0.0.1:{port}/x", timeout=5).text == "ok"


def test_this_servers_own_public_address(web, monkeypatch):
    """Reached from here, a service that listens for this server only would answer."""
    monkeypatch.setattr(N, "is_inner", lambda ip: False)
    with pytest.raises(N.Refused):
        N.connect("127.0.0.1", web[0], 5)


# ---------------------------------------------------------------- nothing beside it

def test_every_other_way_out_is_listed():
    """A new place that opens an address by itself fails here. If a turn, a form, a record
    or another server can choose the host, use net_reach; if not, list it with the reason."""
    verb = r"(?:get|post|put|patch|delete|head|options|request|stream)"
    pat = re.compile(r"\burlopen\(|build_opener\(|create_connection\(|"
                     rf"\brequests\.(?:{verb}|Session)\(|httpx\.(?:{verb}|(?:Async)?Client)\(|"
                     r"client\.HTTPS?Connection\(|websockets\.connect\(|aiohttp\.ClientSession\(|"
                     r"smtplib\.SMTP(?:_SSL)?$|open_connection\(|"
                     # a browser with neither the door nor a computer's own profile behind it
                     r"chromium\.launch(?:_persistent_context)?\((?!\*\*browser_door)")
    ours = re.compile(r"net_reach\.urlopen\(")
    known = json.loads((Path(__file__).parent / "net_ways_out.json").read_text())
    found: dict[str, int] = {}
    for p in sorted((ROOT / "neo").rglob("*.py")):
        rel = str(p.relative_to(ROOT))
        if "/tests/" in rel or p.name in ("conftest.py", "net_reach.py") or p.name.startswith("test_"):
            continue
        n = sum(1 for x in p.read_text(errors="replace").splitlines()
                if pat.search(ours.sub("", x)) and not x.lstrip().startswith("#"))
        if n:
            found[rel] = n
    assert {f: n for f, n in found.items() if n > known.get(f, [0])[0]} == {}
    assert all(len(v) == 2 and v[1] for v in known.values())
