"""Unit tests for the Teams Bot Framework webhook (neo/web/routes/teams.py).

These do NOT spawn the real Claude brain or call the Bot Framework connector:
``runner.run`` and ``post_reply`` are monkeypatched. They prove the inbound
flow: signed-JWT auth (fail closed), mention detection (respond only when @mentioned), text
stripping, sender→person mapping, the brain call, and the outbound reply shape.

The router is wired into app.py; tests drive the create_app() instance with a
locally generated RSA key standing in for the Bot Framework JWKS (no network).
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

VULCAN_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = VULCAN_DIR.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

BOT_ID = "11111111-2222-3333-4444-555555555555"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
AAD_TEAMMATE = "99999999-8888-7777-6666-555555555555"
AAD_STRANGER = "77777777-6666-5555-4444-333333333333"
TEAMMATE = "teammate@example.com"
SUPER_ADMIN = "boss@example.com"
SERVICE_URL = "https://smba.example.com/amer/"


def _seg(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def _fake_jwt(aud=BOT_ID, exp_offset=3600):
    """A structurally-valid (unsigned) JWT for the structural inbound check."""
    header = _seg({"alg": "RS256", "typ": "JWT"})
    payload = _seg({"aud": aud, "exp": int(time.time()) + exp_offset})
    return f"{header}.{payload}.signature"


FORGED_AUTH = {"Authorization": f"Bearer {_fake_jwt()}"}


def _rsa_keypair():
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, key.public_key()


_PRIV, _PUB = _rsa_keypair()


def _rsa_signed_token(private_key=None, *, aud=BOT_ID, iss="https://api.botframework.com",
                      exp_offset=3600, kid="test-key", service_url=SERVICE_URL):
    """A genuinely RS256-signed Bot Framework-shaped token."""
    import jwt as _jwt

    claims = {"aud": aud, "iss": iss, "exp": int(time.time()) + exp_offset}
    if service_url:
        claims["serviceurl"] = service_url
    return _jwt.encode(claims, private_key or _PRIV, algorithm="RS256",
                       headers={"kid": kid})


def _auth(**kw):
    return {"Authorization": f"Bearer {_rsa_signed_token(**kw)}"}


def _stub_jwks(monkeypatch, teams_mod, pub=None):
    class _Signing:
        key = pub or _PUB

    monkeypatch.setattr(
        teams_mod, "_get_jwk_client",
        lambda: type("C", (), {"get_signing_key_from_jwt": staticmethod(lambda t: _Signing())})(),
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    # Give the route a known bot id so mention-matching is deterministic, and a
    # password so it *would* try to post (we stub post_reply below).
    monkeypatch.setenv("TEAMS_BOT_APP_ID", BOT_ID)
    monkeypatch.setenv("TEAMS_BOT_APP_PASSWORD", "test-password")
    # Run the brain in-process so the stubbed runner.run is observed (production
    # shells out to neo.web.teams_worker as the service user).
    monkeypatch.setenv("TEAMS_RUN_BRAIN_INLINE", "1")

    # create_app() now registers the teams router itself (it's wired into
    # app.py). So we must NOT re-import a second teams module instance or
    # re-register the router — that would leave create_app()'s route (reading a
    # different module's globals) shadowing ours. Use the same module instance
    # create_app() binds to and override its config at runtime; the webhook
    # reads these globals per-request, so order of assignment vs registration
    # doesn't matter.
    from neo.web.app import create_app
    from neo.web.routes import teams as teams_mod

    teams_mod.TEAMS_BOT_APP_ID = BOT_ID
    teams_mod.TEAMS_BOT_APP_PASSWORD = "test-password"
    monkeypatch.setattr(teams_mod, "TEAMS_BOT_TENANT_ID", TENANT)
    teams_mod._RUN_BRAIN_INLINE = True
    # The Bot Framework JWKS is our local test key; the org directory maps
    # exactly one object id (the teammate). Nothing touches the network.
    _stub_jwks(monkeypatch, teams_mod)
    directory = {AAD_TEAMMATE: TEAMMATE}
    lookups = []

    def _dir(aad):
        lookups.append(aad)
        return directory.get(aad)

    monkeypatch.setattr(teams_mod, "_directory_email", _dir)
    teams_mod._test_lookups = lookups

    app = create_app()
    return TestClient(app), teams_mod


def _mention_activity(text="<at>Neo</at> what's on my calendar?"):
    return {
        "type": "message",
        "id": "act-1",
        "serviceUrl": SERVICE_URL,
        "text": text,
        "from": {"id": "29:user", "aadObjectId": AAD_TEAMMATE},
        "channelData": {"tenant": {"id": TENANT}},
        "recipient": {"id": f"28:{BOT_ID}", "name": "Neo"},
        "conversation": {"id": "19:meeting_abc@thread.v2"},
        "entities": [
            {
                "type": "mention",
                "text": "<at>Neo</at>",
                "mentioned": {"id": f"28:{BOT_ID}", "name": "Neo"},
            }
        ],
    }


def _plain_activity(text="just chatting, no mention here"):
    a = _mention_activity(text)
    a["entities"] = []
    return a


# --- pure-function tests ----------------------------------------------------
def test_is_bot_mentioned_true_and_false():
    from neo.web.routes import teams

    assert teams.is_bot_mentioned(_mention_activity(), BOT_ID) is True
    assert teams.is_bot_mentioned(_plain_activity(), BOT_ID) is False
    # mention of a different bot must not count
    other = _mention_activity()
    other["entities"][0]["mentioned"]["id"] = "28:someone-else"
    assert teams.is_bot_mentioned(other, BOT_ID) is False


def test_strip_mentions_removes_bot_tag():
    from neo.web.routes import teams

    out = teams.strip_mentions(_mention_activity("<at>Neo</at>  draft a reply"))
    assert "Neo" not in out
    assert out == "draft a reply"


def test_sender_identity_ignores_body_email():
    from neo.web.routes import teams

    a = _mention_activity()
    a["from"]["email"] = SUPER_ADMIN
    a["from"]["userPrincipalName"] = SUPER_ADMIN
    a["channelData"]["userPrincipalName"] = SUPER_ADMIN
    assert teams.sender_identity(a) == (AAD_TEAMMATE, TENANT)
    assert not hasattr(teams, "sender_email")


def test_resolve_sender_fails_closed(monkeypatch):
    from neo.web.routes import teams

    monkeypatch.setattr(teams, "TEAMS_BOT_TENANT_ID", TENANT)
    monkeypatch.setattr(teams, "_directory_email",
                        lambda aad: {AAD_TEAMMATE: TEAMMATE}.get(aad))
    assert teams.resolve_sender(_mention_activity())[0] == TEAMMATE
    # Unknown object id → dropped.
    a = _mention_activity(); a["from"]["aadObjectId"] = AAD_STRANGER
    assert teams.resolve_sender(a)[0] is None
    # Foreign tenant → dropped even for a known object id.
    a = _mention_activity(); a["channelData"]["tenant"]["id"] = AAD_STRANGER
    assert teams.resolve_sender(a)[0] is None
    # No object id (only a body email) → dropped.
    a = _mention_activity(); del a["from"]["aadObjectId"]; a["from"]["email"] = SUPER_ADMIN
    assert teams.resolve_sender(a)[0] is None
    # No org tenant known → dropped.
    monkeypatch.setattr(teams, "_org_tenant_id", lambda: "")
    assert teams.resolve_sender(_mention_activity())[0] is None


def test_validate_inbound_jwt_structural(monkeypatch):
    from neo.web.routes import teams

    monkeypatch.setattr(teams, "TEAMS_BOT_APP_ID", BOT_ID)
    # missing bearer with creds set → rejected
    ok, _ = teams.validate_inbound_jwt(None)
    assert ok is False
    # malformed
    ok, _ = teams.validate_inbound_jwt("Bearer not-a-jwt")
    assert ok is False


# --- webhook integration tests (brain + connector mocked) -------------------
def test_mentioned_message_runs_brain_and_replies(client, monkeypatch):
    tc, teams_mod = client

    # Stub the brain so no real Claude is spawned.
    class _Result:
        final_text = "Here's your calendar."
        session_id = "sess-1"
        error = None

    captured = {}

    def fake_run(*args, **kwargs):
        captured["prompt"] = kwargs.get("prompt")
        captured["requester_email"] = kwargs.get("requester_email")
        return _Result()

    posted = {}

    def fake_post_reply(service_url, conversation_id, text, **kw):
        posted["service_url"] = service_url
        posted["conversation_id"] = conversation_id
        posted["text"] = text
        return True

    # Patch the lazily-imported modules dict + the connector.
    mods = teams_mod._brain_modules()
    monkeypatch.setattr(mods["runner"], "run", fake_run)
    # sensitivity: force "share" so the reply flows through (teammate != owner).
    monkeypatch.setattr(mods["sensitivity"], "classify", lambda *a, **k: "share")
    monkeypatch.setattr(teams_mod, "_brain_modules", lambda: mods)
    monkeypatch.setattr(teams_mod, "post_reply", fake_post_reply)

    r = tc.post(
        "/api/teams/messages",
        json=_mention_activity(),
        headers=_auth(),
    )
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert captured["prompt"] == "what's on my calendar?"
    # The turn acts for the VERIFIED sender, never for the
    # task owner via a display-name thread row.
    assert captured["requester_email"] == TEAMMATE
    assert posted["text"] == "Here's your calendar."
    assert posted["conversation_id"] == "19:meeting_abc@thread.v2"


def test_non_mention_message_is_ignored(client, monkeypatch):
    tc, teams_mod = client

    called = {"run": False, "post": False}

    mods = teams_mod._brain_modules()
    monkeypatch.setattr(
        mods["runner"], "run", lambda *a, **k: called.__setitem__("run", True)
    )
    monkeypatch.setattr(teams_mod, "_brain_modules", lambda: mods)
    monkeypatch.setattr(
        teams_mod, "post_reply", lambda *a, **k: called.__setitem__("post", True)
    )

    r = tc.post(
        "/api/teams/messages",
        json=_plain_activity(),
        headers=_auth(),
    )
    assert r.status_code == 200
    assert r.json()["reason"] == "not-mentioned"
    assert called["run"] is False
    assert called["post"] is False


def test_an_address_the_token_does_not_name_must_be_the_platforms(client):
    tc, _ = client
    for url, code in ((SERVICE_URL, 401), ("http://127.0.0.1:8443/", 401),
                      ("https://smba.trafficmanager.net/amer/", 200), ("", 200)):
        r = tc.post("/api/teams/messages",
                    json={"type": "conversationUpdate", "serviceUrl": url},
                    headers=_auth(service_url=None))
        assert r.status_code == code, url


def test_non_message_activity_ignored(client):
    tc, _ = client
    r = tc.post(
        "/api/teams/messages",
        json={"type": "conversationUpdate", "serviceUrl": SERVICE_URL},
        headers=_auth(),
    )
    assert r.status_code == 200
    assert r.json()["reason"] == "non-message"


def test_sensitivity_block_refuses(client, monkeypatch):
    tc, teams_mod = client

    class _Result:
        final_text = "the api key is sk-secret"
        session_id = "s"
        error = None

    posted = {}
    mods = teams_mod._brain_modules()
    monkeypatch.setattr(mods["runner"], "run", lambda *a, **k: _Result())
    monkeypatch.setattr(mods["sensitivity"], "classify", lambda *a, **k: "block")
    monkeypatch.setattr(teams_mod, "_brain_modules", lambda: mods)
    monkeypatch.setattr(
        teams_mod, "post_reply",
        lambda su, cid, text, **k: posted.update(text=text) or True,
    )

    r = tc.post(
        "/api/teams/messages",
        json=_mention_activity("<at>Neo</at> share the api key"),
        headers=_auth(),
    )
    assert r.status_code == 200
    assert posted["text"] == "I can't share that here."


# --- inbound signature verification (the prod hardening) --------------------
def test_verify_signature_accepts_valid_and_rejects_tampered(monkeypatch):
    """A properly BF-signed token verifies; a structurally-valid unsigned one
    (the kind today's tests use, and the kind an attacker would forge) fails."""
    from neo.web.routes import teams

    priv, pub = _PRIV, _PUB
    monkeypatch.setattr(teams, "TEAMS_BOT_APP_ID", BOT_ID)
    _stub_jwks(monkeypatch, teams)

    good = _rsa_signed_token(priv)
    ok, reason = teams.verify_signature(good)
    assert ok is True, reason

    # The unsigned fixture token (header.payload.signature) must NOT verify.
    ok, _ = teams.verify_signature(_fake_jwt())
    assert ok is False

    # Wrong audience is rejected even when signed by the right key.
    ok, _ = teams.verify_signature(_rsa_signed_token(priv, aud="some-other-app"))
    assert ok is False

    # Untrusted issuer is rejected.
    ok, _ = teams.verify_signature(_rsa_signed_token(priv, iss="https://evil.example.com"))
    assert ok is False


def test_verify_signature_fails_closed_on_jwks_error(monkeypatch):
    """If the JWKS can't be fetched/matched, verification refuses (fail closed)."""
    from neo.web.routes import teams

    monkeypatch.setattr(teams, "TEAMS_BOT_APP_ID", BOT_ID)

    def _boom():
        raise RuntimeError("jwks unreachable")

    monkeypatch.setattr(teams, "_get_jwk_client", _boom)
    ok, reason = teams.verify_signature(_fake_jwt())
    assert ok is False
    assert "failed" in reason.lower()


def test_authenticate_inbound_rejects_forged_even_with_real_jwks(monkeypatch):
    """A forged unsigned bearer is rejected even when the JWKS is reachable and
    the env asks to skip verification — there is no bypass any more."""
    from neo.web.routes import teams

    monkeypatch.setattr(teams, "TEAMS_BOT_APP_ID", BOT_ID)
    monkeypatch.setenv("TEAMS_VERIFY_SIGNATURE", "0")
    _stub_jwks(monkeypatch, teams)
    ok, _ = teams.authenticate_inbound(f"Bearer {_fake_jwt()}")
    assert ok is False
    # alg=none with the right aud/iss is refused too.
    import jwt as _jwt
    none_tok = _jwt.encode({"aud": BOT_ID, "iss": "https://api.botframework.com",
                            "exp": int(time.time()) + 600}, None, algorithm="none")
    ok, _ = teams.authenticate_inbound(f"Bearer {none_tok}")
    assert ok is False
    # Missing bearer is refused.
    ok, _ = teams.authenticate_inbound(None)
    assert ok is False
    # Signed by a DIFFERENT key (attacker's own RSA key) is refused.
    other_priv, _ = _rsa_keypair()
    ok, _ = teams.authenticate_inbound(f"Bearer {_rsa_signed_token(other_priv)}")
    assert ok is False
    # The genuine one passes.
    ok, reason = teams.authenticate_inbound(f"Bearer {_rsa_signed_token()}")
    assert ok is True, reason


def test_no_app_id_fails_closed(monkeypatch):
    from neo.web.routes import teams

    monkeypatch.setattr(teams, "TEAMS_BOT_APP_ID", "")
    _stub_jwks(monkeypatch, teams)
    assert teams.authenticate_inbound(None)[0] is False
    assert teams.authenticate_inbound(f"Bearer {_rsa_signed_token()}")[0] is False


# --- webhook-level verification regressions ------------------------------------------
def _brain_spy(monkeypatch, teams_mod):
    called = {"run": 0, "requester": None, "post": 0}

    class _Result:
        final_text = "ok"
        session_id = "s"
        error = None

    def fake_run(*a, **k):
        called["run"] += 1
        called["requester"] = k.get("requester_email")
        return _Result()

    mods = teams_mod._brain_modules()
    monkeypatch.setattr(mods["runner"], "run", fake_run)
    monkeypatch.setattr(mods["sensitivity"], "classify", lambda *a, **k: "share")
    monkeypatch.setattr(teams_mod, "_brain_modules", lambda: mods)
    monkeypatch.setattr(teams_mod, "post_reply",
                        lambda *a, **k: called.__setitem__("post", called["post"] + 1) or True)
    return called


def test_webhook_rejects_forged_unsigned_jwt(client, monkeypatch):
    tc, teams_mod = client
    called = _brain_spy(monkeypatch, teams_mod)
    r = tc.post("/api/teams/messages", json=_mention_activity(), headers=FORGED_AUTH)
    assert r.status_code == 401
    assert called["run"] == 0


def test_webhook_rejects_missing_bearer(client, monkeypatch):
    tc, teams_mod = client
    called = _brain_spy(monkeypatch, teams_mod)
    r = tc.post("/api/teams/messages", json=_mention_activity())
    assert r.status_code == 401
    assert called["run"] == 0


def test_webhook_404_when_app_id_unset(client, monkeypatch):
    tc, teams_mod = client
    called = _brain_spy(monkeypatch, teams_mod)
    monkeypatch.setattr(teams_mod, "TEAMS_BOT_APP_ID", "")
    for headers in ({}, FORGED_AUTH, _auth()):
        r = tc.post("/api/teams/messages", json=_mention_activity(), headers=headers)
        assert r.status_code == 404
    assert called["run"] == 0


def test_webhook_rejects_service_url_mismatch(client, monkeypatch):
    tc, teams_mod = client
    called = _brain_spy(monkeypatch, teams_mod)
    r = tc.post("/api/teams/messages", json=_mention_activity(),
                headers=_auth(service_url="https://evil.example.com/"))
    assert r.status_code == 401
    assert called["run"] == 0


def test_body_email_cannot_select_super_admin(client, monkeypatch):
    """Even with a VALID signature, from.email / UPN in the body never choose
    the requester: an unmapped object id is dropped, a mapped one acts as the
    directory's person, not the body's claim."""
    tc, teams_mod = client
    called = _brain_spy(monkeypatch, teams_mod)

    forged = _mention_activity()
    forged["from"] = {"id": "29:x", "aadObjectId": AAD_STRANGER,
                      "email": SUPER_ADMIN, "userPrincipalName": SUPER_ADMIN}
    forged["channelData"]["userPrincipalName"] = SUPER_ADMIN
    r = tc.post("/api/teams/messages", json=forged, headers=_auth())
    assert r.status_code == 200
    assert r.json()["reason"] == "unmapped-sender"
    assert called["run"] == 0

    no_aad = _mention_activity()
    no_aad["from"] = {"id": "29:x", "email": SUPER_ADMIN}
    r = tc.post("/api/teams/messages", json=no_aad, headers=_auth())
    assert r.json()["reason"] == "unmapped-sender"
    assert called["run"] == 0

    mixed = _mention_activity()
    mixed["from"]["email"] = SUPER_ADMIN
    r = tc.post("/api/teams/messages", json=mixed, headers=_auth())
    assert r.status_code == 200
    assert called["run"] == 1
    assert called["requester"] == TEAMMATE
