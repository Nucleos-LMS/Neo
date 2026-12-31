"""Unit tests for the /api/transcribe voice→text endpoint (routes/api.py) and
the Deepgram client (transcribe.py).

Hermetic: throwaway SQLite Store, a fake OAuth client to forge the allowlist
session, and a MONKEYPATCHED ``transcribe.transcribe_audio`` — no Deepgram
network call ever fires.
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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "stt-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "stt-test.db"}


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


def _audio_form(data: bytes = b"\x00\x01fakeaudio", mime: str = "audio/webm"):
    return {"audio": ("recording.webm", data, mime)}


# ---------------------------------------------------------------------------
# Auth gate
# ---------------------------------------------------------------------------


def test_transcribe_401_when_anonymous(client):
    r = client.post(
        "/api/transcribe",
        files=_audio_form(),
        headers={"accept": "application/json"},
    )
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


# ---------------------------------------------------------------------------
# Success — mocked Deepgram
# ---------------------------------------------------------------------------


def test_transcribe_success(client, app, monkeypatch):
    _login(client, app)

    async def _fake(audio, content_type, language=None):
        assert audio == b"\x00\x01fakeaudio"
        assert content_type == "audio/webm"
        return "Hello there, this is a test.", None

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post("/api/transcribe", files=_audio_form())
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "Hello there, this is a test."}


def test_transcribe_uses_mime_field_over_upload_type(client, app, monkeypatch):
    """The explicit ``mime`` form field wins over the multipart part's type."""
    _login(client, app)

    seen: dict = {}

    async def _fake(audio, content_type, language=None):
        seen["ct"] = content_type
        return "ok", None

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post(
        "/api/transcribe",
        data={"mime": "audio/mp4"},
        files={"audio": ("recording.mp4", b"bytes", "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    assert seen["ct"] == "audio/mp4"


def test_transcribe_passes_language_through(client, app, monkeypatch):
    """The live-subtitles page sends a source language; it reaches Deepgram."""
    _login(client, app)

    seen: dict = {}

    async def _fake(audio, content_type, language=None):
        seen["lang"] = language
        return "ciao", None

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post("/api/transcribe", data={"language": "it"}, files=_audio_form())
    assert r.status_code == 200, r.text
    assert seen["lang"] == "it"


def test_transcribe_language_omitted_is_none(client, app, monkeypatch):
    """The voice composer sends no language and must keep the English default."""
    _login(client, app)

    seen: dict = {}

    async def _fake(audio, content_type, language=None):
        seen["lang"] = language
        return "hello", None

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post("/api/transcribe", files=_audio_form())
    assert r.status_code == 200, r.text
    assert seen["lang"] is None


# ---------------------------------------------------------------------------
# Deepgram URL selection
# ---------------------------------------------------------------------------


def test_listen_url_default_is_nova3_english():
    import neo.web.transcribe as t
    assert t._listen_url(None) == t._DEEPGRAM_URL
    assert t._listen_url("en") == t._DEEPGRAM_URL


def test_listen_url_non_english_drops_to_nova2():
    """nova-3 is English-only, so a language request must switch models."""
    import neo.web.transcribe as t
    url = t._listen_url("it")
    assert "model=nova-2" in url
    assert "language=it" in url


def test_listen_url_rejects_junk_language():
    """The language lands in a URL we build — never accept free-form input."""
    import neo.web.transcribe as t
    for junk in ("it&model=evil", "../../x", "italian", "", "IT"):
        assert t._listen_url(junk) == t._DEEPGRAM_URL


# ---------------------------------------------------------------------------
# Error shapes
# ---------------------------------------------------------------------------


def test_transcribe_empty_audio_400(client, app):
    _login(client, app)
    r = client.post(
        "/api/transcribe",
        files={"audio": ("recording.webm", b"", "audio/webm")},
    )
    assert r.status_code == 400
    assert r.json()["error"] == "empty_audio"


def test_transcribe_missing_audio_400(client, app):
    _login(client, app)
    r = client.post("/api/transcribe", data={"mime": "audio/webm"})
    assert r.status_code == 400
    assert r.json()["error"] == "no_audio"


def test_transcribe_stt_unconfigured_502(client, app, monkeypatch):
    _login(client, app)

    async def _fake(audio, content_type, language=None):
        return "", "stt_unconfigured"

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post("/api/transcribe", files=_audio_form())
    assert r.status_code == 502
    assert r.json()["error"] == "stt_unconfigured"


def test_transcribe_stt_failed_502(client, app, monkeypatch):
    _login(client, app)

    async def _fake(audio, content_type, language=None):
        return "", "stt_failed"

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "transcribe_audio", _fake)

    r = client.post("/api/transcribe", files=_audio_form())
    assert r.status_code == 502
    assert r.json()["error"] == "stt_failed"


# ---------------------------------------------------------------------------
# transcribe.transcribe_audio unit — no network (mock httpx)
# ---------------------------------------------------------------------------


def test_transcribe_audio_no_key(monkeypatch):
    import asyncio

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "_deepgram_key", lambda: None)
    text, err = asyncio.run(
        t.transcribe_audio(b"x", "audio/webm")
    )
    assert (text, err) == ("", "stt_unconfigured")


def test_transcribe_audio_parses_transcript(monkeypatch):
    import asyncio

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "_deepgram_key", lambda: "fake-key")

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "results": {
                    "channels": [
                        {"alternatives": [{"transcript": "  hi there  "}]}
                    ]
                }
            }

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, content=None):
            assert headers["Authorization"] == "Token fake-key"
            assert headers["Content-Type"] == "audio/webm"
            return _Resp()

    monkeypatch.setattr(t.httpx, "AsyncClient", _Client)
    text, err = asyncio.run(
        t.transcribe_audio(b"x", "audio/webm")
    )
    assert (text, err) == ("hi there", None)


def test_transcribe_audio_broad_except(monkeypatch):
    import asyncio

    import neo.web.transcribe as t
    monkeypatch.setattr(t, "_deepgram_key", lambda: "fake-key")

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.setattr(t.httpx, "AsyncClient", _Client)
    text, err = asyncio.run(
        t.transcribe_audio(b"x", "audio/webm")
    )
    assert (text, err) == ("", "stt_failed")
