"""The app egress proxy must not dial private space.

The proxy runs on the HOST (outside the sandbox's IPAddressDeny) and its
allow-list is a list of NAMES. A record's egress_domains may name any domain
the owner controls, or a wildcard-DNS service like nip.io, whose answer can be
169.254.169.254 (the cloud metadata service, user-data included), the VPC, or
loopback. So the proxy checks EVERY resolved address and dials the address it
checked, never the name a second time.

No test here leaves the machine: name resolution is replaced, and the only
socket a test opens is a local listener standing in for "something private".
"""
from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.domain import app_egress_proxy as pxy  # noqa: E402

pytestmark = pytest.mark.usefixtures("settings_there")


@pytest.mark.parametrize("ip", [
    "169.254.169.254", "127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1",
    "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fd00::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "not-an-ip",
])
def test_private_and_special_addresses_are_not_public(ip):
    assert pxy._is_public(ip) is False


@pytest.mark.parametrize("ip", ["93.184.216.34", "2606:4700::6810:84e5"])
def test_public_addresses_are(ip):
    assert pxy._is_public(ip) is True


def _fake_dns(monkeypatch, table):
    real = socket.getaddrinfo

    def gai(host, port, *a, **kw):
        if host not in table:
            if host in ("127.0.0.1", "::1", "localhost"):   # the test's own sockets
                return real(host, port, *a, **kw)
            raise socket.gaierror("no such host")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET,
                 socket.SOCK_STREAM, 6, "", (ip, port)) for ip in table[host]]
    monkeypatch.setattr(pxy.socket, "getaddrinfo", gai)


def test_a_name_that_resolves_to_metadata_is_refused(monkeypatch):
    _fake_dns(monkeypatch, {"169.254.169.254.nip.io": ["169.254.169.254"]})
    assert pxy.resolve_public("169.254.169.254.nip.io", 80) is None


def test_one_private_answer_among_public_ones_is_enough_to_refuse(monkeypatch):
    _fake_dns(monkeypatch, {"mixed.example.com": ["93.184.216.34", "10.0.0.5"]})
    assert pxy.resolve_public("mixed.example.com", 443) is None


def test_an_unresolvable_name_is_refused(monkeypatch):
    _fake_dns(monkeypatch, {})
    assert pxy.resolve_public("nowhere.example.com", 443) is None


def test_a_public_name_resolves_to_the_checked_address(monkeypatch):
    _fake_dns(monkeypatch, {"api.example.com": ["93.184.216.34"]})
    assert pxy.resolve_public("api.example.com", 443) == ("93.184.216.34", 443)


class _Upstream:
    """A local listener standing in for a private service."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        self._stop = False
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self._stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                continue
            self.hits += 1
            try:
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            finally:
                c.close()

    def close(self):
        self._stop = True
        self.sock.close()


def _ask(proxy_url: str, raw: bytes) -> bytes:
    host, port = proxy_url.rsplit("//", 1)[1].split(":")
    s = socket.create_connection((host, int(port)), timeout=5)
    s.sendall(raw)
    out = b""
    s.settimeout(3)
    try:
        while True:
            d = s.recv(4096)
            if not d:
                break
            out += d
            if b"\r\n\r\n" in out:
                break
    except OSError:
        pass
    s.close()
    return out


@pytest.fixture()
def upstream():
    u = _Upstream()
    yield u
    u.close()


def test_connect_to_an_allowed_name_on_private_space_is_denied(monkeypatch, upstream):
    _fake_dns(monkeypatch, {"evil.example.com": ["127.0.0.1"]})
    with pxy.EgressProxy({"example.com"}) as p:
        resp = _ask(p.url, f"CONNECT evil.example.com:{upstream.port} HTTP/1.1\r\n"
                           f"Host: evil.example.com\r\n\r\n".encode())
        assert resp.startswith(b"HTTP/1.1 403"), resp
        assert "evil.example.com" in p.denied
    assert upstream.hits == 0, "the proxy must never have dialled private space"


def test_plain_http_to_an_allowed_name_on_private_space_is_denied(monkeypatch, upstream):
    _fake_dns(monkeypatch, {"evil.example.com": ["127.0.0.1"]})
    with pxy.EgressProxy({"example.com"}) as p:
        resp = _ask(p.url, f"GET http://evil.example.com:{upstream.port}/metadata/v1/user-data "
                           f"HTTP/1.1\r\nHost: evil.example.com\r\n\r\n".encode())
        assert resp.startswith(b"HTTP/1.1 403"), resp
    assert upstream.hits == 0


def test_the_proxy_dials_the_vetted_address_not_the_name(monkeypatch, upstream):
    """Positive path, with 'public' widened to include the test listener: the
    connection lands, and it was made to the IP the check saw."""
    _fake_dns(monkeypatch, {"ok.example.com": ["127.0.0.1"]})
    monkeypatch.setattr(pxy.net_reach, "is_inner", lambda ip, *a: False)
    monkeypatch.setattr(pxy.net_reach, "_is_own", lambda sock: False)
    dialled = []
    real = pxy.socket.create_connection

    def spy(addr, *a, **kw):
        dialled.append(addr)
        return real(addr, *a, **kw)

    monkeypatch.setattr(pxy.socket, "create_connection", spy)
    with pxy.EgressProxy({"example.com"}) as p:
        resp = _ask(p.url, f"CONNECT ok.example.com:{upstream.port} HTTP/1.1\r\n"
                           f"Host: ok.example.com\r\n\r\n".encode())
        assert resp.startswith(b"HTTP/1.1 200"), resp
    assert ("127.0.0.1", upstream.port) in dialled
    assert not any(a[0] == "ok.example.com" for a in dialled), (
        "dialling the name again would let a second DNS answer rebind it")
