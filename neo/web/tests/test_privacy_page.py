"""/privacy: true on this server, and nobody's name in the code."""
from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from neo.core import org_config, providers, voice_sessions
from neo.core.storage import Store
from neo.web import org_settings
from neo.web.routes import legal


@pytest.fixture
def page(monkeypatch):
    values: dict = {}
    monkeypatch.delenv("NEO_ASSISTANT_NAME", raising=False)
    monkeypatch.delenv("ECHO_ASSISTANT_NAME", raising=False)
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setattr(org_settings.org_config, "get",
                        lambda key, db=None: values.get(key))
    monkeypatch.setattr(org_settings, "primary_user_email", lambda db=None: "")

    def get(path="/privacy", *, deletable=False, **settings):
        values.clear()
        values.update(settings)
        app = FastAPI()
        legal.register_router(app)
        if deletable:
            app.post(legal._DELETE_ROUTE)(lambda: {})
        r = TestClient(app).get(path)
        assert r.status_code == 200
        return re.sub(r"\s+", " ", r.text)
    return get


def test_names_and_contact_come_from_settings(page):
    html = page(assistant_name="Iris", org_name="Example",
                org_legal_name="Example <Co> LLC", legal_contact_email="help@example.com")
    assert "Example &lt;Co&gt; LLC runs this server" in html
    assert 'href="mailto:help@example.com"' in html
    assert "Iris uses the microphone" in html and "Neo" not in html
    assert "<<" not in html


def test_nothing_of_one_organization_in_the_text(page):
    html = page()
    assert not re.search(r"nucleos|it1|echo\b|assistantgenie", html, re.I)
    assert "The operator runs this server" in html
    assert "Questions? Contact" not in html
    assert "internal" not in html and "team members" not in html


def test_says_what_the_microphone_and_the_ai_do(page):
    html = page()
    for name in ("Deepgram", "ElevenLabs", "Twilio", "Anthropic"):
        assert name in html
    shown = {"openai": "OpenAI", "gemini": "Google", "groq": "Groq",
             "openrouter": "OpenRouter", "anthropic": "Anthropic"}
    assert set(providers.PROVIDERS) == set(shown), "a new AI company: name it on /privacy"
    assert all(n in html for n in shown.values())


def test_periods_match_the_code(page):
    html = page()
    assert f"after {voice_sessions.RETENTION_DAYS} days" in html
    assert f"for {Store.PURGE_AFTER_DAYS} days" in html
    assert org_config.REGISTRY["share_usage_stats"][1] is False


def test_does_not_repeat_the_two_old_untrue_claims(page):
    html = page()
    assert "credentials are stored encrypted" not in html
    assert "removes Neo's access" not in html
    assert "is not erased until your account is deleted" in html
    assert "disconnect a service under Apps" in html


def test_says_who_turns_recording_on_and_that_it_shows(page):
    """The words on the page are the words in the app."""
    from pathlib import Path
    html = page()
    assert "An administrator turns it on" in html
    assert "the next time a recording is uploaded" not in html
    notice = Path(legal.__file__).parents[3] / "web/src/components/HandsFreeToggle.tsx"
    if notice.exists():
        assert "You are being recorded" in html and "You are being recorded" in notice.read_text()


def test_says_that_the_app_asks_before_using_an_ai_company(page):
    from pathlib import Path
    html = page()
    assert "asks for your permission" in html and "you have not agreed to" in html
    assert "Settings, then General, then AI companies" in html
    asks = Path(legal.__file__).parents[3] / "web/src/components/AiPermission.tsx"
    if asks.exists():
        assert "const SECTION = 'AI companies'" in asks.read_text()


def test_deleting_says_what_happens_to_old_sign_ins_and_the_main_owner(page):
    html = page(deletable=True)
    assert "including sign-ins you disconnected earlier" in html
    assert "hands that role to another main administrator" in html
    assert "hands that role" not in page()


def test_delete_button_only_where_it_exists(page, monkeypatch):
    button = "then Delete my account"
    assert button not in page()
    assert "ask us" in page()
    assert button in page(deletable=True)
    monkeypatch.setenv("VULCAN_MULTI_USER", "")
    assert button not in page(deletable=True)


def test_terms_page_unchanged(page):
    html = page("/terms", org_name="Example")
    assert "Acceptable use" in html and "last updated June 2026" in html
