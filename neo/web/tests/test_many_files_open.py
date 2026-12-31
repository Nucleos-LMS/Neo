"""Neo works with more than 1023 files open. select() raises for a descriptor
above that; every test here has one, whatever else runs in this process."""
from __future__ import annotations

import datetime
import json
import os
import resource
import socket
import ssl
import struct
import threading
import time

import pytest

from neo.core import turn_user
from neo.domain import cdp_filter


@pytest.fixture(autouse=True)
def busy():
    """Every descriptor up to 1023 is taken."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < 4096:
        if hard != resource.RLIM_INFINITY and hard < 4096:
            pytest.skip("this account may not open that many files")
        resource.setrlimit(resource.RLIMIT_NOFILE, (4096, hard))
    kept = [os.open(os.devnull, os.O_RDONLY)]
    while kept[-1] < 1024:
        kept.append(os.open(os.devnull, os.O_RDONLY))
    yield
    for fd in kept:
        os.close(fd)
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


class Relay:
    """The pump between a script and a browser; ``tls`` as to a far device."""

    def __init__(self, tls=None, tick=True, **kw):
        self.script, a = socket.socketpair()
        b, self.chrome = socket.socketpair()
        if tls:
            done = threading.Thread(target=lambda: setattr(self, "chrome", tls.wrap_socket(
                self.chrome, server_side=True)))
            done.start()
            ours = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ours.check_hostname, ours.verify_mode = False, ssl.CERT_NONE
            b = ours.wrap_socket(b)
            done.join(10)
        self.ours = (a, b)
        assert min(s.fileno() for s in self.ours) > 1023
        self.checked, self.seen, self.ticks = [], [], []
        if tick:
            kw["tick"] = lambda: self.ticks.append(time.monotonic())
        self.t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
            a, b, self.check, self.seen.append,
            lambda m, why: {"id": m["id"], "error": {"message": why}}), kwargs=kw)
        self.t.start()
        self.chrome.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        self.script.settimeout(5), self.chrome.settimeout(5)
        assert b"101" in self.script.recv(200)
        self.read = {s: cdp_filter._Reader(s) for s in (self.script, self.chrome)}

    def check(self, m):
        self.checked.append(m["method"])
        return "no" if m["method"] == "Bad" else None

    def say(self, sock, **m):
        sock.sendall(cdp_filter.encode(json.dumps(m).encode(), masked=sock is self.script))

    def hear(self, sock, n):
        got, r = [], self.read[sock]
        while len(got) < n:
            got += [json.loads(p) for _f, _o, p, _raw in r.frames()]
            assert len(got) >= n or r.fill(), "the relay hung up"
        return got

    def close(self):
        for s in (self.script, self.chrome, *self.ours):
            s.close()
        self.t.join(5)


@pytest.fixture
def relay():
    made = []

    def make(**kw):
        made.append(Relay(**kw))
        return made[-1]
    yield make
    for r in made:
        r.close()


def test_the_relay_carries_and_refuses(relay):
    r = relay()
    r.say(r.script, id=1, method="Good")
    assert r.hear(r.chrome, 1) == [{"id": 1, "method": "Good"}]
    r.say(r.script, id=2, method="Bad")
    r.say(r.chrome, id=1, result={})
    assert sorted(m["id"] for m in r.hear(r.script, 2)) == [1, 2]
    assert r.checked == ["Good", "Bad"] and r.seen == [{"id": 1, "result": {}}]


def test_the_browser_is_waited_for_after_the_script_ends(relay):
    """Else it sends on what is still held for the script."""
    over, gave_up, said = [], [], [{"id": 9, "method": "Our.last"}]
    r = relay(outbox=lambda: [said.pop()] if over and said else [], hang_up=lambda: over.append(1),
              hung_up=lambda: any(m.get("id") == 9 for m in r.seen), give_up=lambda: gave_up.append(1))
    r.script.close()
    assert r.hear(r.chrome, 1) == [{"id": 9, "method": "Our.last"}]
    r.t.join(.3)
    assert r.t.is_alive()
    r.say(r.chrome, id=9, result={})
    r.t.join(5)
    assert not r.t.is_alive() and over == [1] and not gave_up


@pytest.mark.parametrize("how", ["closed", "reset", "half"])
@pytest.mark.parametrize("side", ["script", "chrome"])
def test_an_end_is_seen_at_once(side, how):
    """A side that closes, is cut off (an error, not an end), or only stops sending."""
    srv = socket.create_server(("127.0.0.1", 0))
    far, near = {}, {}
    for s in ("script", "chrome"):
        far[s] = socket.create_connection(srv.getsockname())
        near[s] = srv.accept()[0]
    assert near["chrome"].fileno() > 1023
    t = threading.Thread(target=cdp_filter.pump, daemon=True, args=(
        near["script"], near["chrome"], lambda m: None, lambda m: None, lambda m, w: m))
    t.start()
    try:
        far["chrome"].sendall(b"HTTP/1.1 101 x\r\n\r\n")
        assert b"101" in far["script"].recv(200)
        time.sleep(.1)
        assert t.is_alive()
        if how == "reset":
            far[side].setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        far[side].shutdown(socket.SHUT_WR) if how == "half" else far[side].close()
        t.join(3)
        assert not t.is_alive()
    finally:
        for s in (*far.values(), *near.values(), srv):
            s.close()


def test_a_socket_closed_on_our_side_ends_it():
    a, b = socket.socketpair()
    a.close()
    with pytest.raises(ValueError):
        cdp_filter._readable([b, a], 0)
    b.close()


def test_the_clock_goes_on_while_nothing_is_said(relay):
    r = relay()
    time.sleep(3.4)
    assert 2 <= len(r.ticks) <= 3
    assert all(.9 < b - a < 1.5 for a, b in zip(r.ticks, r.ticks[1:]))


def test_nothing_stays_behind_in_the_encryption(relay, tmp_path):
    """What TLS has already taken off the socket is no longer there to wait for."""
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
            .not_valid_after(now + datetime.timedelta(days=2)).sign(key, hashes.SHA256()))
    pem = tmp_path / "x.pem"
    pem.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    r = relay(tls=ctx, tick=False)
    left, real = [], r.ours[1].recv

    def sip(n):                       # small reads, so that some of a record stays behind
        d = real(min(n, 1000))
        left.append(r.ours[1].pending())
        return d
    r.ours[1].recv = sip
    r.say(r.script, id=1, method="Good")
    assert r.hear(r.chrome, 1)[0]["id"] == 1
    big = "x" * 50_000
    r.chrome.sendall(b"".join(cdp_filter.encode(json.dumps({"id": n, "result": big}).encode())
                              for n in range(3)))
    assert [m["id"] for m in r.hear(r.script, 3)] == [0, 1, 2]
    assert max(left) > 0


def test_an_account_is_still_held(monkeypatch):
    """Or what a stopped turn left running would go on."""
    monkeypatch.setattr(turn_user, "_stop_command", lambda *a: ["sh", "-c", "echo held; cat"])
    with turn_user._held("neo-turn-99") as still:
        assert still()
    monkeypatch.setattr(turn_user, "_stop_command", lambda *a: ["true"])
    with pytest.raises(turn_user.TurnUserUnavailable):
        with turn_user._held("neo-turn-99"):
            pass
