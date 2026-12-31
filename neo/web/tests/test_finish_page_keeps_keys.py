"""A sign-in that goes wrong halfway must not print the account's keys."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from neo.domain.app_plugins.salesforce import connect as salesforce


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(salesforce, "_load_client", lambda: {})
    monkeypatch.setattr(salesforce.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(salesforce.oauth_state, "pkce_take", lambda *a: "v")
    app = FastAPI()
    app.include_router(salesforce.router)

    @app.get("/sign-in")
    def sign_in(request: salesforce.Request):
        request.session["user"] = {"email": "ana@example.com"}
        return {}

    app.add_middleware(SessionMiddleware, secret_key="t")
    with TestClient(app) as c:
        c.get("/sign-in")
        yield c


@pytest.mark.parametrize("reply", [
    {"access_token": "AAA-live", "refresh_token": "RRR-live"},     # no instance_url
    {"refresh_token": "RRR-live", "id_token": "III-live"},         # no access_token
])
def test_a_reply_missing_a_field_is_not_printed(client, monkeypatch, reply):
    monkeypatch.setattr(salesforce, "_exchange_code", lambda cfg, code, verifier: dict(reply))
    r = client.get("/auth/salesforce/callback?code=c&state=s")
    assert r.status_code == 400
    for v in reply.values():
        assert v not in r.text


def test_the_reason_is_still_shown(client, monkeypatch):
    monkeypatch.setattr(salesforce, "_exchange_code", lambda cfg, code, verifier: {
        "error": "invalid_grant", "error_description": "expired <b>code</b>"})
    r = client.get("/auth/salesforce/callback?code=c&state=s")
    assert "invalid_grant: expired &lt;b&gt;code&lt;/b&gt;" in r.text
