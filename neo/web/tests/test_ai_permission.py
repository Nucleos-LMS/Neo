"""Nothing goes to an outside AI company before the person said yes to that
company; saying no leaves the rest of Neo working."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import ai_consent as ac  # noqa: E402
from neo.core import engines, org_config, providers  # noqa: E402
from neo.core import spawn_options as so  # noqa: E402
from neo.web import transcribe, tts  # noqa: E402
from neo.web.tests.test_delete_my_account import (  # noqa: E402,F401
    BOSS, GUS, KIM, PAT, _browser, _signin, _sso, app)

pytestmark = pytest.mark.real_ai_permission
URL = "/api/me/ai-companies"


@pytest.fixture(autouse=True)
def _voice_keys(monkeypatch):
    monkeypatch.setattr(transcribe, "_deepgram_key", lambda: None)
    monkeypatch.setattr(tts, "_eleven_key", lambda: None)
    for spec in providers.PROVIDERS.values():
        if spec.get("key") and spec["key"] != "ANTHROPIC_API_KEY":
            monkeypatch.delenv(spec["key"], raising=False)


def _voice_on(monkeypatch):
    monkeypatch.setattr(transcribe, "_deepgram_key", lambda: "k")
    monkeypatch.setattr(tts, "_eleven_key", lambda: "k")


def _yes(app, who, *services):
    ac.record(who, services, services, db=app.state.store)


def _listed(c):
    return [r["service"] for r in c.get(URL).json()["companies"]]


# -- the list is what is really connected -------------------------------------

def test_the_page_lists_what_is_connected_and_nothing_else(app, monkeypatch):
    c = _signin(app)
    assert _listed(c) == ["anthropic"]
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    _voice_on(monkeypatch)
    assert _listed(c) == ["anthropic", "openai", "deepgram", "elevenlabs"]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setattr(so, "org_api_key_source", lambda: "")
    assert _listed(c) == ["openai", "deepgram", "elevenlabs"]


def test_names_come_from_the_setting(app):
    s = app.state.store
    org_config.set("ai_company_names", json.dumps({"anthropic": "Acme Brains"}), db=s)
    assert _signin(app).get(URL).json()["companies"][0]["name"] == "Acme Brains"
    assert "Acme Brains" in ac.message("anthropic", db=s)


# -- the answer ---------------------------------------------------------------

def test_an_existing_member_is_asked_once(app):
    c = _signin(app)
    assert c.get(URL).json()["ask"] is True
    r = c.post(URL, json={"shown": ["anthropic"], "agreed": ["anthropic"]})
    assert r.status_code == 200 and r.json()["ask"] is False
    assert _signin(app).get(URL).json()["ask"] is False
    assert _signin(app, KIM).get(URL).json()["ask"] is True


def test_no_is_kept_and_not_asked_again(app, monkeypatch):
    c = _signin(app)
    c.post(URL, json={"shown": ["anthropic"], "agreed": []})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    st = c.get(URL).json()
    assert st["ask"] is False and st["answered"] is True
    assert not any(r["agreed"] for r in st["companies"])


def test_a_company_added_later_is_asked_about_and_waits(app, monkeypatch):
    _yes(app, PAT, "anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    c, s = _signin(app), app.state.store
    assert c.get(URL).json()["ask"] is True
    assert ac.allows(PAT, "anthropic", db=s) and not ac.allows(PAT, "openai", db=s)


def test_a_yes_can_be_taken_back(app):
    s = app.state.store
    _yes(app, PAT, "anthropic")
    assert so.auth_env({}, PAT, s).authorized
    _signin(app).post(URL, json={"shown": ["anthropic"], "agreed": []})
    assert not so.auth_env({}, PAT, s).authorized


def test_nobody_agrees_to_a_company_they_were_not_shown(app):
    c = _signin(app)
    c.post(URL, json={"shown": ["anthropic"], "agreed": ["anthropic", "openai", "groq"]})
    c.post(URL, json={"shown": ["groq"], "agreed": ["groq"]})       # not connected
    assert ac.answer(PAT, db=app.state.store)["agreed"] == ["anthropic"]


def test_neo_cannot_answer_for_the_person(app):
    from neo.web.turn_auth import INJECTED_MARK, JOB_MARK
    for mark in ({INJECTED_MARK: 7}, {JOB_MARK: "j"}):
        r = _sso(app, PAT, **mark).post(URL, json={"shown": ["anthropic"], "agreed": ["anthropic"]})
        assert r.status_code in (401, 403)
    assert ac.answer(PAT, db=app.state.store) is None


@pytest.mark.parametrize("body", [{}, {"shown": [], "agreed": []}, {"shown": "anthropic", "agreed": []},
                                  {"shown": ["anthropic"]}, {"shown": [1], "agreed": []}])
def test_a_broken_answer_is_refused(app, body):
    assert _signin(app).post(URL, json=body).status_code == 400
    assert ac.answer(PAT, db=app.state.store) is None


def test_signed_out_and_plain_forms_are_refused(app):
    assert _browser(app).get(URL).status_code == 401
    assert _browser(app).post(URL, json={"shown": ["anthropic"], "agreed": []}).status_code == 401
    assert _signin(app).post(URL, content='{"shown":["anthropic"],"agreed":["anthropic"]}',
                             headers={"content-type": "text/plain"}).status_code == 415


def test_it_works_on_a_server_for_one_person(app, monkeypatch):
    c = _signin(app)
    monkeypatch.delenv("VULCAN_MULTI_USER")
    assert c.get(URL).status_code == 200


# -- nothing is sent without it -----------------------------------------------

def test_no_claude_call_before_the_yes(app):
    s = app.state.store
    for transport in (so.TRANSPORT_CLI, so.TRANSPORT_MESSAGES):
        d = so.auth_env({}, PAT, s, transport=transport)
        assert not d.authorized and d.reason == so.REFUSE_NO_PERMISSION
        assert not (d.env.get(so.KEY_ENV) or d.env.get(so.TOKEN_ENV))
    _yes(app, PAT, "anthropic")
    assert so.auth_env({}, PAT, s).authorized
    assert not so.auth_env({}, KIM, s).authorized


def test_the_inbox_sweep_needs_the_primary_users_yes(app):
    s = app.state.store
    org_config.set("primary_user_email", BOSS, db=s)
    assert not so.auth_env({}, None, s, system_job="triage").authorized
    assert so.auth_env({}, None, s, system_job="swarm_review").authorized   # code, nobody's mail
    _yes(app, BOSS, "anthropic")
    assert so.auth_env({}, None, s, system_job="triage").authorized


def test_the_thread_says_where_to_choose(app):
    b = so.billing_block(PAT, app.state.store)
    assert b["state"] == ac.BLOCK_STATE
    assert "Anthropic (Claude)" in b["message"] and "/app/settings/general" in b["message"]
    _yes(app, PAT, "anthropic")
    assert so.billing_block(PAT, app.state.store) is None


def test_the_block_names_the_company_of_the_picked_model(app, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    _yes(app, PAT, "openai")
    s = app.state.store
    assert so.billing_block(PAT, s, model="gpt-5") is None
    assert so.billing_block(PAT, s)["state"] == ac.BLOCK_STATE


def test_nothing_connected_is_not_blamed_on_the_person(app, monkeypatch):
    monkeypatch.setattr(so, "org_api_key_source", lambda: "")
    assert so.billing_block(PAT, app.state.store) is None
    d = so.auth_env({}, PAT, app.state.store)
    assert not d.authorized and d.reason == so.REFUSE_NO_ORG_KEY


def test_no_other_model_company_before_the_yes(app, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    s = app.state.store
    _yes(app, PAT, "anthropic")
    cred = providers.credential("openai", PAT, s)
    assert not providers.usable(cred) and "sk-x" not in repr(cred)
    assert "permission" in providers.refusal_text("openai", cred, "gpt-5")
    assert providers.has_key("openai", PAT)                    # still offered in the picker
    monkeypatch.setattr(engines, "_store", lambda: s)
    assert engines._engine_auth(engines.ENGINES["codex"], PAT, s)[0] == {}
    _yes(app, PAT, "openai")
    assert providers.credential("openai", PAT, s) == "sk-x"
    assert engines._engine_auth(engines.ENGINES["codex"], PAT, s)[0]


def test_no_sound_leaves_before_the_yes(app, monkeypatch):
    _voice_on(monkeypatch)
    sent = []

    async def heard(*a, **k):
        sent.append("hear")
        return "hi", None

    async def spoke(*a, **k):
        sent.append("speak")
        return b"x", None
    monkeypatch.setattr(transcribe, "transcribe_audio", heard)
    monkeypatch.setattr(tts, "synthesize", spoke)
    c = _signin(app)

    def calls():
        cookie = c.cookies.get("vulcan_session")
        with c.websocket_connect("/api/transcribe/live",
                                 headers={"cookie": f"vulcan_session={cookie}"}) as ws:
            live = ws.receive_json()
        return [c.post("/api/transcribe", files={"audio": ("a.webm", b"abc", "audio/webm")}),
                c.post("/api/tts", json={"text": "hello"}),
                c.post("/api/tts/stream", json={"text": "hello"}),
                c.post("/api/translate", json={"text": "ciao"})], live
    rs, live = calls()
    assert [(r.status_code, r.json()["error"]) for r in rs] == [(403, "ai_permission")] * 4
    assert live == {"type": "error", "error": "ai_permission"} and sent == []
    _yes(app, PAT, "deepgram", "elevenlabs")
    assert c.post("/api/transcribe", files={"audio": ("a.webm", b"abc", "audio/webm")}).status_code == 200
    assert c.post("/api/tts", json={"text": "hello"}).status_code == 200
    assert sent == ["hear", "speak"]


def test_an_answer_that_cannot_be_read_is_a_no(app):
    s = app.state.store
    _yes(app, PAT, "anthropic")
    c = sqlite3.connect(s.db_path)
    c.execute("UPDATE ai_consent SET agreed = 'garbage'")
    c.commit()
    c.close()
    assert not ac.allows(PAT, "anthropic", db=s)
    assert not so.auth_env({}, PAT, s).authorized
    assert _signin(app).get(URL).status_code == 503


# -- saying no leaves the app usable ------------------------------------------

def test_the_app_works_without_a_yes(app):
    c = _signin(app)
    c.post(URL, json={"shown": ["anthropic"], "agreed": []})
    for path in ("/api/tasks", "/api/settings", "/api/me/account/deletion"):
        assert c.get(path).status_code == 200, path


def test_deleting_the_account_removes_the_answer(app):
    from neo.web.tests.test_delete_my_account import GO
    _yes(app, PAT, "anthropic")
    _yes(app, KIM, "anthropic")
    assert _signin(app).post("/api/me/account/delete", json=GO).status_code == 200
    assert ac.answer(PAT, db=app.state.store) is None
    assert ac.answer(KIM, db=app.state.store)


# -- the policy is one tap away -----------------------------------------------

@pytest.mark.parametrize("page", ["login.html", "signup.html"])
def test_the_sign_in_pages_link_to_the_policy(page):
    html = (Path(__file__).resolve().parents[1] / "templates" / page).read_text()
    assert 'href="/privacy"' in html
