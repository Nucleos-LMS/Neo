"""/api/phone — self-serve phone numbers + SMS verification (PSTN slice 2).

Pins: session required; every action is the REQUESTER's own account; another
user's number answers 404 (fail closed, existence not revealed) for verify
and delete — even for a super admin; per-requester rate limits; and no real
SMS ever leaves a test (``sms_verify._send_sms`` is monkeypatched, and the
Twilio-facing approvals.send_sms is replaced with a bomb).
"""
import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

ALEX = "alex@example.com"
HARP = "harp@example.com"
NUM = "+14135550100"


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
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "phone-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g")

    from neo.channels.voice import sms_verify
    import neo.core.approvals as approvals
    from neo.web.routes import phone

    def bomb(*a, **k):
        raise AssertionError("a test reached the real Twilio sender")

    sent = []
    monkeypatch.setattr(approvals, "send_sms", bomb)
    monkeypatch.setattr(sms_verify, "_send_sms", lambda n, b: sent.append((n, b)) or True)
    # These tests read the code out of the text body, so pin the SMS channel
    # (the default is "call" since slice 3), and make a stray call a bomb.
    monkeypatch.setenv("PHONE_VERIFY_CHANNEL", "sms")
    monkeypatch.setattr(sms_verify, "_place_code_call", bomb)
    monkeypatch.setattr(phone, "_HITS", type(phone._HITS)(phone._HITS.default_factory))
    return {"sent": sent, "tmp": tmp_path}


@pytest.fixture
def app(env):
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role=None):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    app.state.store.upsert_user(email, name=email.split("@")[0])
    if role:
        app.state.store.set_user_role(email, role)


def _code(env, idx=-1):
    body = env["sent"][idx][1]
    return "".join(ch for ch in body.split("code is ")[1][:7] if ch.isdigit())


def _wrong(code):
    return f"{(int(code) + 1) % 10**6:06d}"


def test_unauthenticated_refused(client):
    assert client.get("/api/phone/numbers").status_code == 401
    assert client.post("/api/phone/register", json={"number": NUM}).status_code == 401
    assert client.post("/api/phone/verify", json={"number": NUM, "code": "1"}).status_code == 401
    assert client.delete(f"/api/phone/numbers/{NUM}").status_code == 401


def test_register_verify_list_delete_roundtrip(client, app, env):
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": "(413) 555-0100"})
    assert r.status_code == 200, r.text
    assert r.json()["sent"] is True
    nums = client.get("/api/phone/numbers").json()["numbers"]
    assert [n["number"] for n in nums] == [NUM]
    assert nums[0]["verified"] is False and nums[0]["pending"]

    r = client.post("/api/phone/verify", json={"number": NUM, "code": _wrong(_code(env))})
    assert r.status_code == 400 and r.json()["error"] == "wrong_code"
    r = client.post("/api/phone/verify", json={"number": NUM, "code": _code(env)})
    assert r.status_code == 200, r.text
    assert r.json()["numbers"][0]["verified"] is True

    from neo.channels.voice import phone_auth
    assert phone_auth.resolve_caller(NUM) == ALEX

    r = client.delete("/api/phone/numbers/%2B14135550100")
    assert r.status_code == 200, r.text
    assert r.json()["numbers"] == []
    assert phone_auth.resolve_caller(NUM) is None


def test_register_always_targets_requester(client, app, env):
    """A body 'email' is ignored — self-serve only."""
    _login(client, app, HARP)
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM, "email": HARP})
    assert r.status_code == 200
    from neo.channels.voice import phone_auth
    assert phone_auth.list_numbers(HARP) == []
    assert phone_auth.list_numbers(ALEX)[0]["number"] == NUM


def test_cannot_verify_or_delete_someone_elses_number(client, app, env):
    _login(client, app, ALEX)
    client.post("/api/phone/register", json={"number": NUM})
    code = _code(env)
    # Harper — even as super admin — gets 404 on Alex's number.
    _login(client, app, HARP, role="super_admin")
    assert client.get("/api/phone/numbers").json()["numbers"] == []
    r = client.post("/api/phone/verify", json={"number": NUM, "code": code})
    assert r.status_code == 404
    r = client.delete(f"/api/phone/numbers/{NUM}")
    assert r.status_code == 404
    from neo.channels.voice import phone_auth
    assert phone_auth.list_numbers(ALEX)[0]["verified"] is False
    assert phone_auth.resolve_caller(NUM) is None


def test_taken_number_is_409(client, app, env):
    _login(client, app, ALEX)
    client.post("/api/phone/register", json={"number": NUM})
    client.post("/api/phone/verify", json={"number": NUM, "code": _code(env)})
    _login(client, app, HARP)
    r = client.post("/api/phone/register", json={"number": NUM})
    assert r.status_code == 409


def test_invalid_number_422_and_no_send(client, app, env):
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": "12"})
    assert r.status_code == 422
    assert env["sent"] == []


def test_resend_throttle_surfaces_429(client, app, env):
    _login(client, app, ALEX)
    assert client.post("/api/phone/register", json={"number": NUM}).status_code == 200
    r = client.post("/api/phone/register", json={"number": NUM})
    assert r.status_code == 429 and r.json()["error"] == "throttled"
    assert int(r.headers["Retry-After"]) >= 1


def test_send_failure_502(client, app, env, monkeypatch):
    from neo.channels.voice import sms_verify
    monkeypatch.setattr(sms_verify, "_send_sms", lambda n, b: False)
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM})
    assert r.status_code == 502
    assert r.json()["error"] == "send_failed" and r.json()["channel"] == "sms"


def test_failed_call_names_call_channel(client, app, env, monkeypatch):
    from neo.channels.voice import sms_verify
    monkeypatch.setattr(sms_verify, "_place_code_call", lambda n, c, **k: False)
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM, "channel": "call"})
    assert r.status_code == 502 and r.json()["channel"] == "call"


def test_register_rate_limit_per_requester(client, app, env, monkeypatch):
    from neo.web.routes import phone
    monkeypatch.setattr(phone, "REGISTER_LIMIT", (2, 3600))
    _login(client, app, ALEX)
    for i in range(2):
        r = client.post("/api/phone/register", json={"number": f"+1413555010{i}"})
        assert r.status_code == 200, r.text
    r = client.post("/api/phone/register", json={"number": "+14135550109"})
    assert r.status_code == 429 and r.json()["error"] == "rate_limited"
    # another requester has their own budget
    _login(client, app, HARP)
    assert client.post("/api/phone/register", json={"number": "+14135550199"}).status_code == 200


def test_verify_rate_limit_per_requester(client, app, env, monkeypatch):
    from neo.web.routes import phone
    monkeypatch.setattr(phone, "VERIFY_LIMIT", (2, 3600))
    _login(client, app, ALEX)
    client.post("/api/phone/register", json={"number": NUM})
    for _ in range(2):
        r = client.post("/api/phone/verify", json={"number": NUM, "code": _wrong(_code(env))})
        assert r.status_code == 400
    r = client.post("/api/phone/verify", json={"number": NUM, "code": _code(env)})
    assert r.status_code == 429


# ------------------------------------------------- slice 3: delivery channel

def test_register_by_call_reports_channel(client, app, env, monkeypatch):
    from neo.channels.voice import sms_verify
    calls = []
    monkeypatch.setattr(sms_verify, "_place_code_call",
                        lambda n, c, **k: calls.append((n, c)) or True)
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM, "channel": "call"})
    assert r.status_code == 200, r.text
    assert r.json()["channel"] == "call" and r.json()["sent"] is True
    assert [n for n, _ in calls] == [NUM] and env["sent"] == []
    r = client.post("/api/phone/verify", json={"number": NUM, "code": calls[0][1]})
    assert r.status_code == 200, r.text


def test_register_default_channel_follows_config(client, app, env):
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM})
    assert r.json()["channel"] == "sms"  # fixture pins PHONE_VERIFY_CHANNEL=sms


def test_register_bad_channel_is_422_and_sends_nothing(client, app, env):
    _login(client, app, ALEX)
    r = client.post("/api/phone/register", json={"number": NUM, "channel": "fax"})
    assert r.status_code == 422 and r.json()["error"] == "invalid_channel"
    assert env["sent"] == []
