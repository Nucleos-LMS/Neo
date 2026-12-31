"""Unit tests for the /api/tts text→voice endpoint (routes/api.py) and the
ElevenLabs client (tts.py).

Hermetic: throwaway SQLite Store, a fake OAuth client to forge the allowlist
session, and a MONKEYPATCHED ``tts.synthesize`` — no ElevenLabs network call
ever fires.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "tts-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "tts-test.db"}


@pytest.fixture
def app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


# ---------------------------------------------------------------------------
# Auth gate
# ---------------------------------------------------------------------------


def test_tts_401_when_anonymous(client):
    r = client.post(
        "/api/tts",
        json={"text": "hello"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


# ---------------------------------------------------------------------------
# Success — mocked ElevenLabs
# ---------------------------------------------------------------------------


def test_tts_success_returns_mp3(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text):
        assert "hello there" in text
        return b"ID3fake-mp3-bytes", None

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)

    r = client.post("/api/tts", json={"text": "hello there"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert r.content == b"ID3fake-mp3-bytes"


def test_tts_strips_markdown_before_synthesis(client, app, monkeypatch):
    """The route runs speakable_text — the synth never sees markdown syntax."""
    _login(client, app)

    seen: dict = {}

    async def _fake(text):
        seen["text"] = text
        return b"mp3", None

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)

    r = client.post(
        "/api/tts",
        json={"text": "See [the doc](https://x.com/d) for **details**."},
    )
    assert r.status_code == 200, r.text
    assert seen["text"] == "See the doc for details."


# ---------------------------------------------------------------------------
# Error shapes
# ---------------------------------------------------------------------------


def test_tts_missing_text_400(client, app):
    _login(client, app)
    r = client.post("/api/tts", json={})
    assert r.status_code == 400
    assert r.json()["error"] == "no_text"


def test_tts_blank_text_400(client, app):
    _login(client, app)
    r = client.post("/api/tts", json={"text": "   "})
    assert r.status_code == 400
    assert r.json()["error"] == "no_text"


def test_tts_bad_json_400(client, app):
    _login(client, app)
    r = client.post(
        "/api/tts", content=b"not json", headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 400
    assert r.json()["error"] == "bad_json"


def test_tts_unconfigured_502(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text):
        return b"", "tts_unconfigured"

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)

    r = client.post("/api/tts", json={"text": "hello"})
    assert r.status_code == 502
    assert r.json()["error"] == "tts_unconfigured"


def test_tts_failed_502(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text):
        return b"", "tts_failed"

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)

    r = client.post("/api/tts", json={"text": "hello"})
    assert r.status_code == 502
    assert r.json()["error"] == "tts_failed"


# ---------------------------------------------------------------------------
# speakable_text — markdown → speech
# ---------------------------------------------------------------------------


def test_speakable_links_speak_their_label():
    import neo.web.tts as tts
    assert tts.speakable_text("Open [the folder](https://sp.com/x).") == "Open the folder."


def test_speakable_bare_urls_become_a_link():
    import neo.web.tts as tts
    assert tts.speakable_text("See https://example.com/very/long?q=1 now") == "See a link now"


def test_speakable_code_fence_is_skipped():
    import neo.web.tts as tts
    out = tts.speakable_text("Run this:\n```bash\nrm -rf /tmp/x\n```\nThen done.")
    assert "rm -rf" not in out
    assert "Code block omitted" in out
    assert "Then done." in out


def test_speakable_strips_emphasis_headings_lists():
    import neo.web.tts as tts
    md = "# Plan\n\n- **First** step\n- _Second_ step\n\n> a quote"
    out = tts.speakable_text(md)
    assert "#" not in out and "*" not in out and "_" not in out and ">" not in out
    assert "First step" in out and "Second step" in out and "a quote" in out


def test_speakable_images_dropped():
    import neo.web.tts as tts
    assert tts.speakable_text("Look ![shot](/api/x.png) here") == "Look here"


def test_speakable_caps_length_on_sentence():
    import neo.web.tts as tts
    long = ("This is a sentence. " * 400).strip()
    out = tts.speakable_text(long)
    assert len(out) <= tts.MAX_TTS_CHARS
    assert out.endswith(".")


# ---------------------------------------------------------------------------
# tts.synthesize unit — no network (mock httpx)
# ---------------------------------------------------------------------------


def test_synthesize_no_key(monkeypatch):
    import asyncio

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: None)
    audio, err = asyncio.run(tts.synthesize("hello"))
    assert (audio, err) == (b"", "tts_unconfigured")


def test_synthesize_returns_audio(monkeypatch):
    import asyncio

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: "fake-key")
    monkeypatch.setattr(tts, "_voice_id", lambda: "voice123")

    class _Resp:
        content = b"mp3-bytes"

        def raise_for_status(self):
            pass

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            assert "voice123" in url
            assert headers["xi-api-key"] == "fake-key"
            assert json["text"] == "hello"
            return _Resp()

    monkeypatch.setattr(tts.httpx, "AsyncClient", _Client)
    audio, err = asyncio.run(tts.synthesize("hello"))
    assert (audio, err) == (b"mp3-bytes", None)


def test_synthesize_broad_except(monkeypatch):
    import asyncio

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: "fake-key")

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.setattr(tts.httpx, "AsyncClient", _Client)
    audio, err = asyncio.run(tts.synthesize("hello"))
    assert (audio, err) == (b"", "tts_failed")


def test_synthesize_empty_text_fails_cleanly(monkeypatch):
    import asyncio

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: "fake-key")
    audio, err = asyncio.run(tts.synthesize("   "))
    assert (audio, err) == (b"", "tts_failed")


def test_default_voice_matches_phone_agent():
    """One voice across surfaces: the web fallback must be the phone agent's
    default voice id (neo/channels/voice/server.py)."""
    import neo.web.tts as tts
    assert tts._DEFAULT_VOICE_ID == "pFZP5JQG7iQjIQuC4Bku"


# ---------------------------------------------------------------------------
# URL mode + stash — the CSP-safe path the SPA actually uses (default-src
# 'self' with no media-src refuses blob:/data: audio, so the element plays a
# same-origin GET instead)
# ---------------------------------------------------------------------------


def test_tts_as_url_returns_same_origin_url_and_get_plays_it(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text):
        return b"ID3stashed-mp3", None

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)

    r = client.post("/api/tts", json={"text": "hello there", "as_url": True})
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith("/api/tts/audio/")  # same-origin, CSP 'self'

    r2 = client.get(url)
    assert r2.status_code == 200
    assert r2.headers["content-type"].startswith("audio/mpeg")
    assert r2.content == b"ID3stashed-mp3"


def test_tts_audio_get_requires_session(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text):
        return b"ID3x", None

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _fake)
    url = client.post("/api/tts", json={"text": "hi", "as_url": True}).json()["url"]

    anon = TestClient(app)
    assert anon.get(url).status_code == 401


def test_tts_audio_unknown_key_404(client, app):
    _login(client, app)
    r = client.get("/api/tts/audio/not-a-real-key")
    assert r.status_code == 404


def test_stash_expires_and_caps():
    import neo.web.tts as tts

    tts._STASH.clear()
    key = tts.stash_audio(b"a", now=1000.0)
    assert tts.stashed_audio(key, now=1000.0 + tts.STASH_TTL_SECS - 1) == b"a"
    assert tts.stashed_audio(key, now=1000.0 + tts.STASH_TTL_SECS + 1) is None

    tts._STASH.clear()
    keys = [tts.stash_audio(str(i).encode(), now=2000.0) for i in range(tts.STASH_MAX + 5)]
    assert len(tts._STASH) <= tts.STASH_MAX
    # newest entries survive the cap; the very first were evicted
    assert tts.stashed_audio(keys[-1], now=2000.0) is not None
    assert tts.stashed_audio(keys[0], now=2000.0) is None
    tts._STASH.clear()


# ---------------------------------------------------------------------------
# Word cursor: {timestamps: true} returns the spoken text and
# ElevenLabs' character alignment; any failure of /with-timestamps falls back
# to the plain endpoint so a highlight never costs the reply its sound.
# ---------------------------------------------------------------------------


def test_tts_timestamps_returns_speech_and_alignment(client, app, monkeypatch):
    _login(client, app)
    seen = {}

    async def _fake(text):
        seen["text"] = text
        return b"ID3ts", {"chars": text, "starts": [0.1 * i for i in range(len(text))]}, None

    async def _plain(text):  # must NOT be used when timestamps are asked for
        raise AssertionError("plain synthesize called")

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize_with_timestamps", _fake)
    monkeypatch.setattr(tts, "synthesize", _plain)
    r = client.post("/api/tts", json={"text": "**Hi** there", "as_url": True, "timestamps": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["speech"] == "Hi there" == seen["text"]
    assert body["alignment"]["chars"] == "Hi there"
    assert client.get(body["url"]).content == b"ID3ts"


def test_tts_without_timestamps_flag_is_unchanged(client, app, monkeypatch):
    _login(client, app)

    async def _plain(text):
        return b"ID3plain", None

    async def _ts(text):
        raise AssertionError("timestamps endpoint called")

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "synthesize", _plain)
    monkeypatch.setattr(tts, "synthesize_with_timestamps", _ts)
    r = client.post("/api/tts", json={"text": "hello", "as_url": True})
    assert r.status_code == 200
    assert set(r.json()) == {"url"}


class _JsonClient:
    """httpx.AsyncClient stand-in: POSTs return `payload` (or raise it)."""

    payload: object = None
    urls: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        type(self).urls.append(url)
        p = type(self).payload
        if isinstance(p, Exception):
            raise p

        class _R:
            content = b"plain-mp3"

            def raise_for_status(self):
                pass

            def json(self):
                return p

        return _R()


def test_synthesize_with_timestamps_decodes_audio_and_alignment(monkeypatch):
    import asyncio
    import base64

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k")
    monkeypatch.setattr(tts, "_voice_id", lambda: "v")
    _JsonClient.urls = []
    _JsonClient.payload = {
        "audio_base64": base64.b64encode(b"mp3!").decode(),
        "alignment": {
            "characters": list("Hi"),
            "character_start_times_seconds": [0.0, 0.12345],
            "character_end_times_seconds": [0.1, 0.2],
        },
    }
    monkeypatch.setattr(tts.httpx, "AsyncClient", _JsonClient)
    audio, al, err = asyncio.run(tts.synthesize_with_timestamps("Hi"))
    assert err is None and audio == b"mp3!"
    assert al == {"chars": "Hi", "starts": [0.0, 0.123]}
    assert _JsonClient.urls[0].split("?")[0].endswith("/v/with-timestamps")


def test_synthesize_with_timestamps_falls_back_to_plain(monkeypatch):
    import asyncio

    import neo.web.tts as tts
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k")
    _JsonClient.urls = []
    _JsonClient.payload = {"detail": "nope"}  # no audio_base64

    async def _plain(text):
        return b"plain", None

    monkeypatch.setattr(tts.httpx, "AsyncClient", _JsonClient)
    monkeypatch.setattr(tts, "synthesize", _plain)
    assert asyncio.run(tts.synthesize_with_timestamps("Hi")) == (b"plain", None, None)


def test_compact_alignment_rejects_malformed():
    import neo.web.tts as tts
    assert tts.compact_alignment(None) is None
    assert tts.compact_alignment({"characters": ["a"], "character_start_times_seconds": []}) is None
    assert tts.compact_alignment({"characters": ["ab"], "character_start_times_seconds": [0]}) is None
    assert tts.compact_alignment({"characters": ["a"], "character_start_times_seconds": ["x"]}) is None
    assert tts.compact_alignment({"characters": ["a", "b"], "character_start_times_seconds": [0, 1]}) == {
        "chars": "ab", "starts": [0.0, 1.0]}
