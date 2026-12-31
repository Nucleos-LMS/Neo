"""The sealed bridge's token handshake, server side.

Desktop app 0.8.0+ runs Chrome on a pipe behind a loopback gate that demands
``Authorization: Bearer <token>``; the token rides the device-authenticated
heartbeat as ``cdp_token``. The server must:

  * store it in the device's runtime presence, bound to the cdp_url it came
    with;
  * never return it in any listing / status JSON, and never log it;
  * send it on every server-side CDP connect (browser_session's two
    connect_over_cdp paths + /json/version, social_browser.open_bridge,
    app_runner via BridgeRelay, tools/bridge_tab_gc);
  * keep legacy beats (no token) working but flag ``bridge_insecure``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    ALEX, _login, app, client, env,
)

TOKEN = "tok_" + "Q" * 39  # shape of a base64url 32-byte token; a sentinel
URL = "https://sealed.example/cdp"


@pytest.fixture(autouse=True)
def _as_installed(monkeypatch):
    monkeypatch.delenv("NEO_ALLOW_OLD_DESKTOP", raising=False)


def _pair(client, label="Mac-mini · alex"):
    r = client.post("/api/desktop/pair", json={"label": label})
    assert r.status_code == 200, r.text
    return r.json()


def _beat(client, tok, **extra):
    body = {"secret": tok["token"], "label": "Mac-mini · alex", **extra}
    r = client.post("/api/desktop/register", json=body)
    assert r.status_code == 200, r.text
    return r


def test_register_stores_token_and_never_lists_or_logs_it(client, app, env, caplog):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    caplog.set_level(logging.DEBUG)
    r = _beat(client, tok, cdp_url=URL, cdp_token=TOKEN, version="0.8.0")
    assert TOKEN not in r.text

    from neo.core import devices as dv
    entry = dv._load_bridge()["devices"][tok["device_id"]]
    assert entry["cdp_token"] == TOKEN
    assert entry["bridge_insecure"] is False

    # Never in any listing the browser (or a CLI) sees.
    status = client.get("/api/desktop/status")
    assert TOKEN not in status.text
    dev = status.json()["devices"][0]
    assert dev["bridge_insecure"] is False and "cdp_token" not in dev
    assert TOKEN not in json.dumps(dv.visible_devices(ALEX))
    assert TOKEN not in json.dumps(dv.runtime_for(ALEX))
    assert TOKEN not in json.dumps(dv.pick_device(ALEX))

    # Never logged.
    assert TOKEN not in caplog.text

    # Handed out only as the header, only for exactly that URL.
    did = tok["device_id"]
    assert dv.cdp_headers(URL, did) == {"Authorization": "Bearer " + TOKEN}
    assert dv.cdp_headers(URL + "/", did) == {"Authorization": "Bearer " + TOKEN}
    assert dv.cdp_headers("https://other.example/cdp", did) == {}
    assert dv.cdp_headers(None, did) == {}


def test_an_unlocked_browser_is_not_used_and_the_computer_can_still_be_updated(client, app, env, tmp_path,
                                                                            monkeypatch):
    """An app older than 0.8.0 leaves its browser open to anyone holding the URL."""
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, cdp_url=URL, version="0.7.0")
    from neo.core import devices as dv
    published = tmp_path / "manifest.json"      # the real one is not in the repo
    published.write_text(json.dumps({"version": "0.8.8"}))
    monkeypatch.setattr(dv, "DESKTOP_MANIFEST", published)
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert not dev["bridge_ready"] and dev["bridge_insecure"] is True
    assert not dv._load_bridge()["devices"][tok["device_id"]].get("cdp_url")
    assert dv.runtime_for(ALEX, tok["device_id"]) is None
    # The way out of it does not ride the tunnel.
    r = client.post(f"/api/desktop/devices/{dev['label']}/update")
    assert r.status_code == 200, r.text
    # A presence-only beat carries the verdict forward rather than clearing it.
    _beat(client, tok, bridge={"running": False})
    assert client.get("/api/desktop/status").json()["devices"][0]["bridge_insecure"] is True
    # Upgrading to a locked app clears it, and an unlocked tunnel ends the locked one.
    _beat(client, tok, cdp_url=URL, cdp_token=TOKEN)
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["bridge_ready"] and dev["bridge_insecure"] is False
    _beat(client, tok, cdp_url="https://new.example/cdp")
    assert not client.get("/api/desktop/status").json()["devices"][0]["bridge_ready"]
    assert dv.cdp_headers(URL, tok["device_id"]) == {}
    assert "cdp_token" not in dv._load_bridge()["devices"][tok["device_id"]]


def test_an_administrator_can_keep_an_old_app_working(client, app, env, monkeypatch):
    monkeypatch.setenv("NEO_ALLOW_OLD_DESKTOP", "true")
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, cdp_url=URL, version="0.7.0")
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["bridge_ready"] is True and dev["bridge_insecure"] is True


def test_spa_shows_the_insecure_notice():
    src = (Path(__file__).resolve().parents[3] / "web" / "src" / "pages"
           / "SettingsPage.tsx").read_text()
    assert "bridge_insecure" in src
    assert "Update the Neo app on this computer: its browser connection isn't locked" in src


# --- every connect path sends the header ------------------------------------

class _FakeGate:
    """A loopback /json/version that records the Authorization header."""

    def __init__(self):
        self.seen: list[str | None] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
            auth = None
            for ln in data.decode("latin1").split("\r\n")[1:]:
                if ln.lower().startswith("authorization:"):
                    auth = ln.split(":", 1)[1].strip()
            self.seen.append(auth)
            if auth == "Bearer " + TOKEN:
                body = json.dumps({"webSocketDebuggerUrl":
                                   f"ws://127.0.0.1:{self.port}/devtools/browser/x"}).encode()
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                          b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            else:
                c.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            c.close()

    def close(self):
        self.sock.close()


@pytest.fixture
def gate():
    g = _FakeGate()
    yield g
    g.close()


def test_ws_endpoint_resolvers_send_the_header(gate):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    hdr = {"Authorization": "Bearer " + TOKEN}
    assert sb._bridge_ws_endpoint(gate.base) is None          # no header -> 401
    assert sb._bridge_ws_endpoint(gate.base, hdr).endswith("/devtools/browser/x")
    assert asyncio.run(bs._desktop_ws_endpoint(gate.base)) is None
    assert asyncio.run(bs._desktop_ws_endpoint(gate.base, hdr)).endswith("/devtools/browser/x")
    assert gate.seen == [None, "Bearer " + TOKEN, None, "Bearer " + TOKEN]


def test_a_slow_computer_is_asked_twice_for_its_browser(monkeypatch):
    import io
    from neo.web.routes import browser_session as bs
    asked = []

    def get(req, timeout):
        asked.append(req.full_url)
        if len(asked) == 1:
            raise TimeoutError("slow line")
        return io.BytesIO(b'{"webSocketDebuggerUrl": "ws://localhost:9222/devtools/browser/x"}')
    monkeypatch.setattr(bs.browser_door, "device_get", get)
    assert asyncio.run(bs._desktop_ws_endpoint("https://air.example")) == \
        "wss://air.example/devtools/browser/x"
    assert asked == ["https://air.example/json/version"] * 2


def test_open_bridge_passes_headers_to_connect_over_cdp(monkeypatch, gate):
    from neo.core import devices as dv
    from neo.domain import social_browser as sb
    monkeypatch.setattr(dv, "runtime_for", lambda *a, **k: {
        "device_id": "d1", "label": "Mac", "cdp_url": gate.base,
        "owner_email": ALEX, "requester": ALEX, "is_owner": True, "pinned": False})
    monkeypatch.setattr(dv, "cdp_headers",
                        lambda url, did=None: {"Authorization": "Bearer " + TOKEN})
    seen = {}

    class _Chromium:
        def connect_over_cdp(self, ws, **kw):
            seen["ws"], seen["kw"] = ws, kw
            raise RuntimeError("stop here")

    class _PW:
        chromium = _Chromium()

    try:
        sb.open_bridge(_PW(), requester=ALEX)
    except Exception:  # noqa: BLE001 — open_bridge may raise its refusal
        pass
    assert seen, "open_bridge never reached connect_over_cdp"
    assert seen["kw"].get("headers") == {"Authorization": "Bearer " + TOKEN}


def test_browser_session_connects_pass_headers():
    """Every server-side connect_over_cdp call in browser_session carries the
    device gate's header (structural: they live deep in request handlers)."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
           / "browser_session.py").read_text()
    calls = src.split("pw.chromium.connect_over_cdp(")[1:]
    assert len(calls) >= 2
    for c in calls:
        assert "headers=hdrs" in c[:200], c[:200]
    assert src.count("_cdp_headers(") >= len(calls) + 1  # def + each call site


def test_app_runner_hands_headers_to_the_relay_not_the_sandbox(monkeypatch, gate):
    from neo.core import devices as dv
    from neo.domain import app_runner as ar
    monkeypatch.setattr(dv, "runtime_for", lambda *a, **k: {
        "device_id": "d1", "label": "Mac", "cdp_url": gate.base,
        "owner_email": ALEX, "requester": ALEX, "is_owner": True, "pinned": False})
    monkeypatch.setattr(dv, "cdp_headers",
                        lambda url, did=None: {"Authorization": "Bearer " + TOKEN})
    monkeypatch.setattr(ar, "setting", lambda *a, **k: None)
    b = ar.device_browser(ALEX, "slug", {})
    assert b and b["headers"] == {"Authorization": "Bearer " + TOKEN}
    src = (Path(ar.__file__)).read_text()
    assert 'headers=(bridge or {}).get("headers")' in src
    # run.json's bridge block is built from ws/is_owner/label only.
    blk = src[src.index('"bridge": ({"ws": relay.url'):][:200]
    assert "headers" not in blk


def test_bridge_relay_injects_authorization_upstream():
    from neo.domain import app_egress_proxy as pxy
    head = (b"GET /devtools/browser/x HTTP/1.1\r\nHost: 127.0.0.1:1\r\n"
            b"Authorization: Bearer forged\r\nUpgrade: websocket")
    out = pxy._inject_headers(pxy._rewrite_host(head, "t.example"),
                              {"Authorization": "Bearer " + TOKEN})
    lines = out.split(b"\r\n")
    assert b"Host: t.example" in lines
    assert lines.count(b"Authorization: Bearer " + TOKEN.encode()) == 1
    assert b"Authorization: Bearer forged" not in lines
    assert pxy._inject_headers(head, None) == head

    # End to end through a live relay: the upstream sees the injected header.
    up = socket.socket()
    up.bind(("127.0.0.1", 0))
    up.listen(1)
    got = {}

    def serve():
        c, _ = up.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        got["head"] = data
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    port = up.getsockname()[1]
    with pxy.BridgeRelay(f"ws://127.0.0.1:{port}/devtools/browser/x",
                         headers={"Authorization": "Bearer " + TOKEN}) as relay:
        rport = int(relay.url.split(":")[2].split("/")[0])
        s = socket.create_connection(("127.0.0.1", rport), timeout=5)
        s.sendall(b"GET /devtools/browser/x HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                  b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        s.settimeout(5)
        resp = s.recv(100)
        s.close()
    up.close()
    assert resp.startswith(b"HTTP/1.1 101")
    assert b"Authorization: Bearer " + TOKEN.encode() in got["head"]


def test_tab_gc_sends_the_header():
    src = (Path(__file__).resolve().parents[3] / "tools" / "bridge_tab_gc.py").read_text()
    assert "devices.cdp_headers(" in src and "**auth" in src
