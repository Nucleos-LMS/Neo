"""Unit tests for the /api/translate subtitle endpoint (routes/api.py) and the
Anthropic client (translate.py).

Hermetic: throwaway SQLite Store, a fake OAuth client to forge the allowlist
session, and either a MONKEYPATCHED ``translate.translate`` or a stubbed
``intelligence.acomplete`` — no Anthropic network call ever fires.

The load-bearing behaviour proved here is that an EMPTY translation is a
success, not an error: silence and chunk-overlap duplicates both legitimately
translate to nothing, and the page must not surface those as failures.
"""
from __future__ import annotations

import asyncio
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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "tr-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "tr-test.db"}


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


def test_translate_401_when_anonymous(client):
    r = client.post("/api/translate", json={"text": "ciao"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


# ---------------------------------------------------------------------------
# Endpoint behaviour — mocked translator
# ---------------------------------------------------------------------------


def test_translate_success(client, app, monkeypatch):
    _login(client, app)

    seen: dict = {}

    async def _fake(text, *, source_lang="it", target_lang="en", context="", **kw):
        seen.update(text=text, source_lang=source_lang,
                    target_lang=target_lang, context=context)
        return "Where are we going?", None

    import neo.web.translate as tr
    monkeypatch.setattr(tr, "translate", _fake)

    r = client.post("/api/translate", json={
        "text": "Dove andiamo?",
        "source_lang": "it",
        "target_lang": "en",
        "context": "prior line",
    })
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "Where are we going?"}
    assert seen["text"] == "Dove andiamo?"
    assert seen["source_lang"] == "it"
    assert seen["context"] == "prior line"


def test_translate_empty_result_is_success(client, app, monkeypatch):
    """Silence / overlap duplicates return "" and must NOT read as an error."""
    _login(client, app)

    async def _fake(text, **kw):
        return "", None

    import neo.web.translate as tr
    monkeypatch.setattr(tr, "translate", _fake)

    r = client.post("/api/translate", json={"text": "..."})
    assert r.status_code == 200, r.text
    assert r.json() == {"text": ""}


def test_translate_defaults_italian_to_english(client, app, monkeypatch):
    _login(client, app)

    seen: dict = {}

    async def _fake(text, *, source_lang="it", target_lang="en", context="", **kw):
        seen.update(source_lang=source_lang, target_lang=target_lang)
        return "ok", None

    import neo.web.translate as tr
    monkeypatch.setattr(tr, "translate", _fake)

    r = client.post("/api/translate", json={"text": "ciao"})
    assert r.status_code == 200, r.text
    assert seen == {"source_lang": "it", "target_lang": "en"}


def test_translate_missing_text_400(client, app):
    _login(client, app)
    r = client.post("/api/translate", json={"source_lang": "it"})
    assert r.status_code == 400
    assert r.json()["error"] == "no_text"


def test_translate_non_dict_body_400(client, app):
    _login(client, app)
    r = client.post("/api/translate", json=["not", "a", "dict"])
    assert r.status_code == 400
    assert r.json()["error"] == "bad_json"


def test_translate_bad_lang_400(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text, **kw):
        return "", "bad_lang"

    import neo.web.translate as tr
    monkeypatch.setattr(tr, "translate", _fake)

    r = client.post("/api/translate", json={"text": "x", "source_lang": "nope"})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_lang"


def test_translate_failed_502(client, app, monkeypatch):
    _login(client, app)

    async def _fake(text, **kw):
        return "", "translate_failed"

    import neo.web.translate as tr
    monkeypatch.setattr(tr, "translate", _fake)

    r = client.post("/api/translate", json={"text": "x"})
    assert r.status_code == 502
    assert r.json()["error"] == "translate_failed"


# ---------------------------------------------------------------------------
# translate.translate unit — no network
# ---------------------------------------------------------------------------


def test_translate_empty_text_short_circuits(monkeypatch):
    """No key lookup, no HTTP call — an empty chunk is just nothing."""
    import neo.web.translate as tr

    def _boom(**kw):
        raise AssertionError("must not reach the API key for empty input")

    monkeypatch.setattr(tr.intelligence, "configured", _boom)
    assert asyncio.run(tr.translate("   ")) == ("", None)


def test_translate_no_key(monkeypatch):
    import neo.web.translate as tr
    monkeypatch.setattr(tr.intelligence, "configured", lambda **kw: False)
    assert asyncio.run(tr.translate("ciao")) == ("", "translate_unconfigured")


def test_translate_rejects_bad_lang(monkeypatch):
    import neo.web.translate as tr
    monkeypatch.setattr(tr.intelligence, "configured", lambda **kw: True)
    assert asyncio.run(tr.translate("ciao", source_lang="italiano"))[1] == "bad_lang"
    assert asyncio.run(tr.translate("ciao", target_lang="e n"))[1] == "bad_lang"


def _stub_anthropic(monkeypatch, reply: str, captured: dict):
    import neo.web.translate as tr

    async def _acomplete(prompt, **kwargs):
        captured["prompt"] = prompt
        captured["kwargs"] = kwargs
        return reply

    monkeypatch.setattr(tr.intelligence, "configured", lambda **kw: True)
    monkeypatch.setattr(tr.intelligence, "acomplete", _acomplete)
    return tr


def test_translate_parses_and_strips(monkeypatch):
    captured: dict = {}
    tr = _stub_anthropic(monkeypatch, "  Where are we going?  ", captured)
    text, err = asyncio.run(tr.translate("Dove andiamo?", source_lang="it"))
    assert (text, err) == ("Where are we going?", None)
    # The engine owns credentials and model choice; translate only declares
    # which purpose it is calling as.
    assert captured["kwargs"]["purpose"] == "translate"
    assert "Dove andiamo?" in captured["prompt"]


def test_translate_includes_context_when_given(monkeypatch):
    captured: dict = {}
    tr = _stub_anthropic(monkeypatch, "and then?", captured)
    asyncio.run(tr.translate("E poi?", context="Ciao  =>  Hello"))
    prompt = captured["prompt"]
    assert "PREVIOUS lines" in prompt
    assert "Ciao  =>  Hello" in prompt


def test_translate_omits_context_block_when_empty(monkeypatch):
    captured: dict = {}
    tr = _stub_anthropic(monkeypatch, "hello", captured)
    asyncio.run(tr.translate("Ciao"))
    assert "PREVIOUS lines" not in captured["prompt"]


def test_translate_clips_oversized_input(monkeypatch):
    captured: dict = {}
    tr = _stub_anthropic(monkeypatch, "x", captured)
    asyncio.run(tr.translate("a" * 5000, context="c" * 5000))
    prompt = captured["prompt"]
    # Exactly the cap survives, and not one character more.
    assert "a" * tr._MAX_INPUT_CHARS in prompt
    assert "a" * (tr._MAX_INPUT_CHARS + 1) not in prompt
    assert "c" * tr._MAX_CONTEXT_CHARS in prompt
    assert "c" * (tr._MAX_CONTEXT_CHARS + 1) not in prompt


@pytest.mark.parametrize("reply", [
    "NONE",
    "none",
    "None.",
    "(No output - this is identical to the previous line already subtitled.)",
    "[nothing to translate]",
    "   ",
])
def test_translate_swallows_nothing_to_say_replies(monkeypatch, reply):
    """Asked for "nothing", the model answers with a meta-comment — which would
    otherwise render ON SCREEN as a subtitle. It must come back empty."""
    tr = _stub_anthropic(monkeypatch, reply, {})
    assert asyncio.run(tr.translate("mmm ehm", source_lang="it")) == ("", None)


@pytest.mark.parametrize("reply", [
    "Get out! (laughs) Now!",
    "(Sighing) Fine, I'll do it.",
    "None of your business.",
])
def test_translate_keeps_real_lines_containing_parens_or_none(monkeypatch, reply):
    """The guard must not eat legitimate subtitles that merely contain parens
    or start with the word "none"."""
    tr = _stub_anthropic(monkeypatch, reply, {})
    assert asyncio.run(tr.translate("x", source_lang="it")) == (reply, None)


def test_translate_broad_except(monkeypatch):
    import neo.web.translate as tr

    # The engine swallows transport failures and answers None; translate
    # must turn that into the clean error code.
    async def _acomplete(prompt, **kwargs):
        return None

    monkeypatch.setattr(tr.intelligence, "configured", lambda **kw: True)
    monkeypatch.setattr(tr.intelligence, "acomplete", _acomplete)
    assert asyncio.run(tr.translate("ciao")) == ("", "translate_failed")
