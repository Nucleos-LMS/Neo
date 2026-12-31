"""Live speech-to-text: the /api/transcribe/live websocket (routes/api.py) and
its Deepgram relay (transcribe_live.py).

Hermetic: a FAKE upstream socket stands in for Deepgram — no network, no key
read from disk (``key_fn`` / ``_deepgram_key`` are patched).
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.web import transcribe_live  # noqa: E402


def _dg(text: str, final: bool) -> str:
    return json.dumps({
        "type": "Results", "is_final": final,
        "channel": {"alternatives": [{"transcript": text}]},
    })


class FakeUpstream:
    """Deepgram's side: records what it was sent; emits scripted results.

    Each audio chunk received releases the next scripted message; CloseStream
    releases the remainder and ends the iteration (Deepgram flushes, closes)."""

    def __init__(self, script: list[str], die_after: int | None = None):
        self.script = list(script)
        self.sent: list = []
        self.q: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.die_after = die_after

    async def send(self, data):
        self.sent.append(data)
        if isinstance(data, (bytes, bytearray)):
            n_audio = sum(isinstance(x, (bytes, bytearray)) for x in self.sent)
            if self.die_after is not None and n_audio >= self.die_after:
                await self.q.put(RuntimeError("upstream died"))
                return
            if self.script:
                await self.q.put(self.script.pop(0))
        elif '"CloseStream"' in data:
            for m in self.script:
                await self.q.put(m)
            self.script = []
            await self.q.put(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.q.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        self.closed = True


class FakeBrowser:
    """The Starlette-WebSocket surface relay() touches."""

    def __init__(self, frames: list[dict]):
        self.frames = list(frames)
        self.out: list[dict] = []
        self.closed = False

    async def receive(self):
        await asyncio.sleep(0)
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(3600)

    async def send_text(self, s: str):
        self.out.append(json.loads(s))

    async def close(self, code: int = 1000):
        self.closed = True


def _run(browser, upstream, key="k-test"):
    async def connect(url, key_):
        assert "interim_results=true" in url
        assert key_ == key
        return upstream
    asyncio.run(transcribe_live.relay(browser, connect=connect, key_fn=lambda: key))


def test_parse_result_shapes():
    assert transcribe_live.parse_result(_dg("hello", False)) == {"type": "interim", "text": "hello"}
    assert transcribe_live.parse_result(_dg("Hello there.", True)) == {"type": "final", "text": "Hello there."}
    assert transcribe_live.parse_result(_dg("", True)) is None  # silent final
    assert transcribe_live.parse_result(json.dumps({"type": "Metadata"})) is None
    assert transcribe_live.parse_result("not json") is None


def test_relays_interims_finals_then_done():
    up = FakeUpstream([_dg("hel", False), _dg("Hello", True), _dg("wor", False), _dg("world.", True)])
    br = FakeBrowser([
        {"type": "websocket.receive", "bytes": b"a1"},
        {"type": "websocket.receive", "bytes": b"a2"},
        {"type": "websocket.receive", "text": json.dumps({"type": "stop"})},
    ])
    _run(br, up)
    assert br.out[0] == {"type": "ready"}
    assert br.out[1:] == [
        {"type": "interim", "text": "hel"},
        {"type": "final", "text": "Hello"},
        {"type": "interim", "text": "wor"},
        {"type": "final", "text": "world."},
        {"type": "done"},
    ]
    # Audio forwarded verbatim, then the flush request.
    assert up.sent[:2] == [b"a1", b"a2"]
    assert json.loads(up.sent[-1]) == {"type": "CloseStream"}
    assert up.closed and br.closed


def test_no_key_is_stt_unconfigured_and_never_connects():
    br = FakeBrowser([])

    async def connect(url, key):  # pragma: no cover — must not be called
        raise AssertionError("connected without a key")
    asyncio.run(transcribe_live.relay(br, connect=connect, key_fn=lambda: None))
    assert br.out == [{"type": "error", "error": "stt_unconfigured"}]
    assert br.closed


def test_connect_failure_is_stt_failed():
    br = FakeBrowser([])

    async def connect(url, key):
        raise OSError("boom")
    asyncio.run(transcribe_live.relay(br, connect=connect, key_fn=lambda: "k"))
    assert br.out == [{"type": "error", "error": "stt_failed"}]


def test_upstream_dying_mid_take_ends_in_error_not_done():
    # The client keys its fallback off this: no "done" → transcribe the clip.
    up = FakeUpstream([_dg("partial", True)], die_after=2)
    br = FakeBrowser([
        {"type": "websocket.receive", "bytes": b"a1"},
        {"type": "websocket.receive", "bytes": b"a2"},
    ])
    _run(br, up)
    assert {"type": "final", "text": "partial"} in br.out
    assert br.out[-1] == {"type": "error", "error": "stt_failed"}
    assert {"type": "done"} not in br.out


def test_browser_disconnect_still_flushes_upstream():
    up = FakeUpstream([])
    br = FakeBrowser([
        {"type": "websocket.receive", "bytes": b"a1"},
        {"type": "websocket.disconnect"},
    ])
    _run(br, up)
    assert any(isinstance(x, str) and "CloseStream" in x for x in up.sent)
    assert up.closed


def test_byte_ceiling_stops_forwarding(monkeypatch):
    monkeypatch.setattr(transcribe_live, "MAX_BYTES", 3)
    up = FakeUpstream([])
    br = FakeBrowser([
        {"type": "websocket.receive", "bytes": b"aa"},
        {"type": "websocket.receive", "bytes": b"bb"},  # over the cap: not sent
        {"type": "websocket.receive", "bytes": b"cc"},
    ])
    _run(br, up)
    assert [x for x in up.sent if isinstance(x, bytes)] == [b"aa"]


# ---------------------------------------------------------------------------
# The route: session gate + origin check
# ---------------------------------------------------------------------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "stt-live.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _session_cookie(client, app) -> str:
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    val = client.cookies.get("vulcan_session")
    assert val, "no session cookie minted"
    return val


def test_route_refuses_anonymous(app):
    client = TestClient(app, base_url="https://testserver")
    with client.websocket_connect("/api/transcribe/live") as ws:
        assert ws.receive_json() == {"type": "error", "error": "unauthenticated"}
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_route_relays_for_a_signed_in_user(app, monkeypatch):
    client = TestClient(app, base_url="https://testserver")
    cookie = _session_cookie(client, app)
    up = FakeUpstream([_dg("Hi.", True)])
    real_relay = transcribe_live.relay

    async def fake_relay(ws):
        async def connect(url, key):
            return up
        await real_relay(ws, connect=connect, key_fn=lambda: "k")
    monkeypatch.setattr("neo.web.transcribe_live.relay", fake_relay)
    with client.websocket_connect("/api/transcribe/live",
                                  headers={"cookie": f"vulcan_session={cookie}"}) as ws:
        assert ws.receive_json() == {"type": "ready"}
        ws.send_bytes(b"chunk")
        assert ws.receive_json() == {"type": "final", "text": "Hi."}
        ws.send_text(json.dumps({"type": "stop"}))
        assert ws.receive_json() == {"type": "done"}


def test_route_refuses_cross_site_origin(app):
    client = TestClient(app, base_url="https://testserver")
    cookie = _session_cookie(client, app)
    with client.websocket_connect(
        "/api/transcribe/live",
        headers={"cookie": f"vulcan_session={cookie}", "origin": "https://evil.example"},
    ) as ws:
        assert ws.receive_json() == {"type": "error", "error": "bad_origin"}


# ---------------------------------------------------------------------------
# Per-user cap on simultaneous live sockets (voice design P5 / G9)
# ---------------------------------------------------------------------------

@pytest.fixture
def no_live_slots(monkeypatch):
    # A fresh table per test: a leaked slot from another test must not count.
    monkeypatch.setattr(transcribe_live, "_live", {})


def test_slots_cap_per_user_and_release(no_live_slots):
    assert transcribe_live.MAX_LIVE_PER_USER == 2
    assert transcribe_live.acquire_slot("alex@example.com")
    assert transcribe_live.acquire_slot("Alex@Example.com")  # same user, case-folded
    assert not transcribe_live.acquire_slot("alex@example.com")
    # Another user is unaffected.
    assert transcribe_live.acquire_slot("sam@example.com")
    transcribe_live.release_slot("alex@example.com")
    assert transcribe_live.live_count("alex@example.com") == 1
    assert transcribe_live.acquire_slot("alex@example.com")
    for _ in range(3):  # over-release never goes negative / never mints slots
        transcribe_live.release_slot("alex@example.com")
    assert transcribe_live.live_count("alex@example.com") == 0
    assert transcribe_live.acquire_slot("alex@example.com")
    assert transcribe_live.acquire_slot("alex@example.com")
    assert not transcribe_live.acquire_slot("alex@example.com")


def _held_relay(monkeypatch):
    """A relay that says ready, then holds the socket until the browser sends
    stop or leaves — a live take in progress, no upstream at all."""
    async def fake_relay(ws):
        await ws.send_text(json.dumps({"type": "ready"}))
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("text") and json.loads(msg["text"]).get("type") == "stop":
                break
        await ws.send_text(json.dumps({"type": "done"}))
        await ws.close()
    monkeypatch.setattr("neo.web.transcribe_live.relay", fake_relay)


def test_route_third_live_socket_is_refused_then_released_on_close(app, monkeypatch, no_live_slots):
    _held_relay(monkeypatch)
    client = TestClient(app, base_url="https://testserver")
    cookie = _session_cookie(client, app)
    hdrs = {"cookie": f"vulcan_session={cookie}"}
    with client.websocket_connect("/api/transcribe/live", headers=hdrs) as ws1:
        assert ws1.receive_json() == {"type": "ready"}
        with client.websocket_connect("/api/transcribe/live", headers=hdrs) as ws2:
            assert ws2.receive_json() == {"type": "ready"}
            assert transcribe_live.live_count("alex@example.com") == 2
            with client.websocket_connect("/api/transcribe/live", headers=hdrs) as ws3:
                assert ws3.receive_json() == {"type": "error", "error": "too_many"}
                with pytest.raises(WebSocketDisconnect) as ei:
                    ws3.receive_json()
                assert ei.value.code == 4429
            # The refused socket never held a slot.
            assert transcribe_live.live_count("alex@example.com") == 2
            # ws2 ends normally (stop → done): its slot comes back.
            ws2.send_text(json.dumps({"type": "stop"}))
            assert ws2.receive_json() == {"type": "done"}
        # A new socket fits again while ws1 is still live.
        with client.websocket_connect("/api/transcribe/live", headers=hdrs) as ws4:
            assert ws4.receive_json() == {"type": "ready"}
            ws4.send_text(json.dumps({"type": "stop"}))
            assert ws4.receive_json() == {"type": "done"}
        ws1.send_text(json.dumps({"type": "stop"}))
        assert ws1.receive_json() == {"type": "done"}
    assert transcribe_live.live_count("alex@example.com") == 0


def test_route_releases_slot_when_relay_raises(app, monkeypatch, no_live_slots):
    async def boom(ws):
        raise RuntimeError("relay blew up")
    monkeypatch.setattr("neo.web.transcribe_live.relay", boom)
    client = TestClient(app, base_url="https://testserver")
    cookie = _session_cookie(client, app)
    for _ in range(3):  # more than the cap: each failure gave its slot back
        try:
            with client.websocket_connect("/api/transcribe/live",
                                          headers={"cookie": f"vulcan_session={cookie}"}) as ws:
                ws.receive_json()
        except Exception:  # noqa: BLE001 — the raise surfaces through the client
            pass
    assert transcribe_live.live_count("alex@example.com") == 0


def test_anonymous_and_cross_site_never_take_a_slot(app, no_live_slots):
    client = TestClient(app, base_url="https://testserver")
    with client.websocket_connect("/api/transcribe/live") as ws:
        assert ws.receive_json()["error"] == "unauthenticated"
    cookie = _session_cookie(client, app)
    with client.websocket_connect(
        "/api/transcribe/live",
        headers={"cookie": f"vulcan_session={cookie}", "origin": "https://evil.example"},
    ) as ws:
        assert ws.receive_json()["error"] == "bad_origin"
    assert transcribe_live._live == {}
