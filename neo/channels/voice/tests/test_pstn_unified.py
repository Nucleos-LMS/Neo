"""Unified PSTN transport — the phone agent half (the only call path).

Pins:
  * every refusal from the web app (unverified / unsigned / guest /
    unavailable) is a spoken <Say> + <Hangup/> and NO stream; a verified call
    streams with only the L4 ws token + pstn=1 in the TwiML — the turn token
    never goes to Twilio;
  * the call session coalesces final transcripts into ONE body-mode turn,
    speaks only Neo's replies, and ``close`` flushes + ends exactly once.

No network: the web app is a fake client / monkeypatched ``pstn.inbound``.
"""
from __future__ import annotations

import asyncio
import os

import pytest

os.environ.setdefault("TWILIO_AUTH_TOKEN", "t-test")
os.environ.setdefault("VOICE_ALLOWED_CALLERS", "+15555550101")
os.environ.setdefault("VOICE_STIR_REQUIRED", "false")
os.environ.setdefault("VOICE_WS_SECRET", "ws-test")
os.environ.setdefault("DEEPGRAM_API_KEY", "dg-test")
os.environ.setdefault("ELEVENLABS_API_KEY", "el-test")
os.environ.setdefault("PIPECAT_WS_URL", "wss://example.test/ws")
os.environ.setdefault("VOICE_PUBLIC_URL", "https://example.test")
os.environ.setdefault("INJECT_BRIDGE_SECRET", "inj-test")
os.environ.setdefault("ANTHROPIC_API_KEY", "ant-test-not-real")

from neo.channels.voice import pstn  # noqa: E402

SID = "CA" + "b" * 32
FORM = {"CallSid": SID, "From": "+14135550100", "To": "+12015550142"}


# ------------------------------------------------------------ pure helpers

def test_refusal_twiml_says_and_hangs_up():
    x = pstn.refusal_twiml("unverified")
    assert "isn't verified for Neo" in x and "Settings, Phone numbers" in x
    assert x.rstrip().endswith("<Hangup/></Response>")
    assert "<Connect>" not in x and "<Stream" not in x
    assert "<Hangup/>" in pstn.refusal_twiml("guest")
    assert "<Hangup/>" in pstn.refusal_twiml("unavailable")


def test_speakable_only_echo_messages():
    assert pstn.speakable({"author": "alex@example.com", "kind": "message",
                           "body": "hi", "is_owner": True}) is None
    assert pstn.speakable({"author": "echo", "kind": "call", "body": "Call ended"}) is None
    assert pstn.speakable({"author": "echo", "kind": "progress", "body": "x"}) is None
    assert pstn.speakable({"author": "reminder", "kind": "message", "body": "x"}) is None
    out = pstn.speakable({"author": "echo", "kind": "message",
                          "body": "**Done.** See [the doc](https://x.test/a) "
                                  "or https://y.test/b"})
    assert out == "Done. See the doc or a link"
    assert pstn.speakable({"author": "echo", "kind": "draft",
                           "draft_meta": {"type": "email"}}).startswith("I put a draft")
    long = pstn.speakable({"author": "echo", "kind": "message", "body": "word. " * 400})
    assert len(long) < 800 and long.endswith("The rest is in the thread.")


def test_inbound_fails_closed_when_vulcan_unreachable(monkeypatch):
    monkeypatch.setenv("PSTN_VULCAN_URL", "http://127.0.0.1:9")  # discard port
    assert pstn.inbound("https://x/twilio/voice", FORM, "sig") == \
        {"ok": False, "reason": "unavailable"}


def test_inbound_rejects_incomplete_ok(monkeypatch):
    monkeypatch.setattr(pstn, "_request", lambda *a, **k: (200, {"ok": True}))
    assert pstn.inbound("u", FORM, "s")["ok"] is False


def test_session_handoff_is_once():
    pstn.put_session(SID, {"call_id": "pc-x", "token": "t", "task_number": 1})
    assert pstn.take_session(SID)["call_id"] == "pc-x"
    assert pstn.take_session(SID) is None


# ------------------------------------------------------------- call session

class FakeWebApp:
    def __init__(self):
        self.turns, self.ended, self.stamped = [], [], []
        self.rows: list[dict] = []

    def post_turn(self, call_id, token, body):
        self.turns.append(body)
        mid = len(self.rows) + 1
        self.rows.append({"id": mid, "author": "alex@example.com", "kind": "message",
                          "body": body, "is_owner": True})
        self.rows.append({"id": mid + 1, "author": "echo", "kind": "message",
                          "body": f"you said {body}"})
        return {"ok": True, "turn_id": len(self.turns)}

    def poll(self, tn, token, since):
        return {"messages": [r for r in self.rows if r["id"] > since]}

    def stamp_reply(self, call_id, token, turn_id, ms):
        self.stamped.append(turn_id)

    def end(self, call_id, token, reason):
        self.ended.append(reason)
        return {"ok": True}


SESSION = {"call_id": "pc-1", "token": "tok", "task_number": 7}


def test_session_coalesces_speaks_and_ends_once():
    async def go():
        v, said = FakeWebApp(), []

        async def speak(t):
            said.append(t)

        s = pstn.CallSession(SESSION, speak, client=v, coalesce_sec=0.05, poll_sec=0.01)
        s.on_transcript("what's on")
        s.on_transcript("my calendar")
        s.on_transcript("   ")
        await asyncio.sleep(0.15)
        assert v.turns == ["what's on my calendar"]
        assert await s.poll_once() == 1
        assert said == ["you said what's on my calendar"]
        assert v.stamped == [1]
        s.on_transcript("thanks bye")  # buffered when the caller hangs up
        await s.close()
        await s.close()
        assert v.turns[-1] == "thanks bye" and v.ended == ["hangup"]
        s.on_transcript("after close")
        await asyncio.sleep(0.1)
        assert len(v.turns) == 2

    asyncio.run(go())


# ------------------------------------------------------------ the webhook

@pytest.fixture
def server_client(monkeypatch):
    pytest.importorskip("pipecat")
    from neo.channels.voice import server
    from fastapi.testclient import TestClient
    return server, TestClient(server.app)


@pytest.mark.parametrize("reason", ["unverified", "unsigned", "guest", "unavailable", "bad_request"])
def test_refusals_say_and_hang_up(server_client, monkeypatch, reason):
    server, client = server_client
    monkeypatch.setattr(pstn, "inbound", lambda *a: {"ok": False, "reason": reason})
    r = client.post("/twilio/voice", data=FORM)
    assert r.status_code == 200
    assert "<Say>" in r.text and "<Hangup/>" in r.text and "<Stream" not in r.text
    assert pstn.take_session(SID) is None


def test_verified_streams_without_leaking_turn_token(server_client, monkeypatch):
    server, client = server_client
    sent = {}

    def fake_inbound(url, params, sig):
        sent.update(url=url, params=params, sig=sig)
        return {"ok": True, "call_id": f"pc-{SID}", "task_number": 42,
                "token": "SECRET-TURN-TOKEN", "name": "Alex"}

    monkeypatch.setattr(pstn, "inbound", fake_inbound)
    r = client.post("/twilio/voice", data=FORM, headers={"X-Twilio-Signature": "abc"})
    assert "<Stream" in r.text and 'name="pstn" value="1"' in r.text
    assert "SECRET-TURN-TOKEN" not in r.text
    assert sent["sig"] == "abc" and sent["params"]["From"] == FORM["From"]
    assert sent["url"].endswith("/twilio/voice")
    s = pstn.take_session(SID)
    assert s["token"] == "SECRET-TURN-TOKEN" and s["task_number"] == 42


def test_bridge_adapter_wraps_call_session():
    pytest.importorskip("pipecat")
    from neo.channels.voice import pstn_bridge
    b = pstn_bridge.PstnBridgeProcessor(SESSION, client=FakeWebApp())
    assert isinstance(b.call, pstn.CallSession) and b.call.call_id == "pc-1"
