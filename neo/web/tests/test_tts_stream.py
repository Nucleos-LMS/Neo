"""Streaming TTS (voice design, P3): POST /api/tts/stream + the
GET relay (routes/api.py) over tts.py's stream jobs, and OWNER-BOUND stash
keys (another user's key -> 404).

Hermetic: a FAKE upstream opener stands in for ElevenLabs' streaming
endpoint; ``_eleven_key`` / ``synthesize_with_timestamps`` are patched. No
network call ever fires.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.web import tts  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_tables(monkeypatch):
    monkeypatch.setattr(tts, "_STASH", {})
    monkeypatch.setattr(tts, "_STREAMS", {})
    monkeypatch.delenv("NEO_TTS_STREAM", raising=False)
    monkeypatch.delenv("ECHO_TTS_STREAM", raising=False)


def _opener(chunks, *, fail_after: int | None = None, calls: list | None = None,
            delay: float = 0.0):
    async def open_(text):
        if calls is not None:
            calls.append(text)
        for i, c in enumerate(chunks):
            if fail_after is not None and i >= fail_after:
                raise RuntimeError("upstream died")
            await asyncio.sleep(delay)
            yield c
        if fail_after is not None and fail_after >= len(chunks):
            raise RuntimeError("upstream died")
    return open_


# ---------------------------------------------------------------------------
# Owner-bound stash
# ---------------------------------------------------------------------------


def test_stash_is_bound_to_its_owner():
    key = tts.stash_audio(b"mp3", owner="Alex@Example.com")
    assert tts.stashed_audio(key, owner="alex@example.com") == b"mp3"
    assert tts.stashed_audio(key, owner="sam@example.com") is None
    assert tts.stashed_audio(key) is None  # no owner given ≠ the owner


def test_unowned_stash_stays_readable_for_internal_callers():
    key = tts.stash_audio(b"mp3")
    assert tts.stashed_audio(key) == b"mp3"
    assert tts.stashed_audio(key, owner="anyone@example.com") == b"mp3"


# ---------------------------------------------------------------------------
# Stream jobs
# ---------------------------------------------------------------------------


def test_stream_relays_every_chunk_and_stashes_the_whole_clip():
    calls: list = []

    async def go():
        key = tts.start_stream("Hello there.", "alex@example.com",
                               opener=_opener([b"ID3", b"aa", b"bb"], calls=calls, delay=0.01))
        job = tts.stream_job(key, "alex@example.com")
        assert job is not None
        assert await tts.first_bytes(job) is None
        # Two readers (Safari probes, then plays) share ONE upstream.
        a, b = await asyncio.gather(_collect(tts.read_stream(job)), _collect(tts.read_stream(job)))
        return key, a, b

    key, a, b = asyncio.run(go())
    assert a == b == b"ID3aabb"
    assert calls == ["Hello there."]
    assert tts.stashed_audio(key, owner="alex@example.com") == b"ID3aabb"
    assert tts.stashed_audio(key, owner="sam@example.com") is None


async def _collect(it) -> bytes:
    out = b""
    async for c in it:
        out += c
    return out


def test_stream_job_is_owner_bound():
    async def go():
        key = tts.start_stream("Hi.", "alex@example.com", opener=_opener([b"x"]))
        other = tts.stream_job(key, "sam@example.com")
        mine = tts.stream_job(key, "alex@example.com")
        await mine.task
        return other, mine
    other, mine = asyncio.run(go())
    assert other is None
    assert mine is not None


def test_upstream_failing_before_any_audio_is_an_error_not_silence():
    async def go():
        key = tts.start_stream("Hi.", "alex@example.com", opener=_opener([b"x"], fail_after=0))
        job = tts.stream_job(key, "alex@example.com")
        return key, await tts.first_bytes(job)
    key, err = asyncio.run(go())
    assert err == "tts_failed"
    assert tts.stashed_audio(key, owner="alex@example.com") is None


def test_upstream_dying_mid_clip_ends_the_relay_cleanly():
    async def go():
        key = tts.start_stream("Hi.", "alex@example.com", opener=_opener([b"a", b"b", b"c"], fail_after=2))
        job = tts.stream_job(key, "alex@example.com")
        assert await tts.first_bytes(job) is None
        return await _collect(tts.read_stream(job))
    assert asyncio.run(go()) == b"ab"


def test_stream_byte_ceiling(monkeypatch):
    monkeypatch.setattr(tts, "STREAM_MAX_BYTES", 4)

    async def go():
        key = tts.start_stream("Hi.", None, opener=_opener([b"aa", b"bb", b"cc"]))
        return await _collect(tts.read_stream(tts.stream_job(key, None)))
    assert asyncio.run(go()) == b"aabb"


def test_stream_expires(monkeypatch):
    async def go():
        key = tts.start_stream("Hi.", "a@x.com", opener=_opener([b"a"]), now=100.0)
        await asyncio.sleep(0.01)
        return (tts.stream_job(key, "a@x.com", now=100.0 + tts.STREAM_TTL_SECS - 1) is not None,
                tts.stream_job(key, "a@x.com", now=100.0 + tts.STREAM_TTL_SECS + 1))
    alive, dead = asyncio.run(go())
    assert alive and dead is None


def test_stream_setting_defaults_off(monkeypatch):
    assert tts.stream_enabled() is False
    monkeypatch.setenv("NEO_TTS_STREAM", "1")
    assert tts.stream_enabled() is True
    monkeypatch.setenv("NEO_TTS_STREAM", "0")
    assert tts.stream_enabled() is False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "tts-stream.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com,sam@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _client_as(app, email: str) -> TestClient:
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def test_stream_route_off_by_default_answers_like_timestamps(app, monkeypatch):
    async def fake_ts(text):
        return b"ID3-whole", {"chars": "Hi.", "starts": [0, 0.1, 0.2]}, None
    monkeypatch.setattr(tts, "synthesize_with_timestamps", fake_ts)

    def no_stream(*a, **k):  # pragma: no cover — must not be called when off
        raise AssertionError("streamed while the setting is off")
    monkeypatch.setattr(tts, "start_stream", no_stream)
    with _client_as(app, "alex@example.com") as alex:
        r = alex.post("/api/tts/stream", json={"text": "**Hi.**"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["streamed"] is False
        assert body["speech"] == "Hi."
        assert body["alignment"]["chars"] == "Hi."
        assert body["url"].startswith("/api/tts/audio/")
        assert alex.get(body["url"]).content == b"ID3-whole"


def test_stream_route_on_relays_the_fake_upstream(app, monkeypatch):
    monkeypatch.setenv("NEO_TTS_STREAM", "1")
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k-test")
    calls: list = []
    monkeypatch.setattr(tts, "_eleven_stream", _opener([b"ID3", b"-part1", b"-part2"], calls=calls))
    with _client_as(app, "alex@example.com") as alex:
        r = alex.post("/api/tts/stream", json={"text": "Hello [there](https://x.y)."})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["streamed"] is True
        assert body["alignment"] is None
        assert body["speech"] == "Hello there."
        assert body["url"].startswith("/api/tts/stream/")
        g = alex.get(body["url"])
        assert g.status_code == 200
        assert g.headers["content-type"].startswith("audio/mpeg")
        assert g.content == b"ID3-part1-part2"
        # A second GET (Safari's re-request) reuses the clip, no new synthesis.
        assert alex.get(body["url"]).content == b"ID3-part1-part2"
        assert calls == ["Hello there."]


def test_stream_key_of_another_user_is_404(app, monkeypatch):
    monkeypatch.setenv("NEO_TTS_STREAM", "1")
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k-test")
    monkeypatch.setattr(tts, "_eleven_stream", _opener([b"ID3-secret"], delay=0.05))
    with _client_as(app, "alex@example.com") as alex:
        url = alex.post("/api/tts/stream", json={"text": "Private."}).json()["url"]
        # ONE lifespan per app: a second `with` on the same app re-ran startup
        # and orphaned the first stall sentry, which killed the suite.
        with contextlib.nullcontext(_client_as(app, "sam@example.com")) as sam:
            # While streaming, and…
            assert sam.get(url).status_code == 404
            assert alex.get(url).content == b"ID3-secret"
            # …once it is a plain stash entry.
            assert sam.get(url).status_code == 404
            key = url.rsplit("/", 1)[1]
            assert sam.get(f"/api/tts/audio/{key}").status_code == 404
            assert alex.get(f"/api/tts/audio/{key}").content == b"ID3-secret"


def test_plain_tts_url_of_another_user_is_404(app, monkeypatch):
    async def fake_ts(text):
        return b"ID3-mine", None, None
    monkeypatch.setattr(tts, "synthesize_with_timestamps", fake_ts)
    with _client_as(app, "alex@example.com") as alex:
        url = alex.post("/api/tts", json={"text": "Mine.", "as_url": True, "timestamps": True}).json()["url"]
        # ONE lifespan per app: a second `with` on the same app re-ran startup
        # and orphaned the first stall sentry, which killed the suite.
        with contextlib.nullcontext(_client_as(app, "sam@example.com")) as sam:
            assert sam.get(url).status_code == 404
        assert alex.get(url).content == b"ID3-mine"


def test_stream_upstream_with_no_audio_is_502(app, monkeypatch):
    monkeypatch.setenv("NEO_TTS_STREAM", "1")
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k-test")
    monkeypatch.setattr(tts, "_eleven_stream", _opener([b"x"], fail_after=0))
    with _client_as(app, "alex@example.com") as alex:
        url = alex.post("/api/tts/stream", json={"text": "Hi."}).json()["url"]
        r = alex.get(url)
        assert r.status_code == 502
        assert r.json()["error"] == "tts_failed"


def test_stream_unconfigured_is_502_and_anonymous_401(app, monkeypatch):
    monkeypatch.setenv("NEO_TTS_STREAM", "1")
    monkeypatch.setattr(tts, "_eleven_key", lambda: None)
    with TestClient(app, base_url="https://testserver") as anon:
        assert anon.post("/api/tts/stream", json={"text": "Hi."},
                         headers={"accept": "application/json"}).status_code == 401
        assert anon.get("/api/tts/stream/abc", headers={"accept": "application/json"}).status_code == 401
    with _client_as(app, "alex@example.com") as alex:
        r = alex.post("/api/tts/stream", json={"text": "Hi."})
        assert r.status_code == 502
        assert r.json()["error"] == "tts_unconfigured"
        assert alex.post("/api/tts/stream", json={"text": "  "}).status_code == 400
        assert alex.get("/api/tts/stream/nope").status_code == 404
