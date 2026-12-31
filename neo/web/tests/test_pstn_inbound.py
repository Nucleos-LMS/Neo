"""PSTN as a thin transport — ``POST /api/pstn/inbound`` + the ordinary call path.

Pins (slice 3):
  * fail closed: unsigned / forged signature, unknown, UNVERIFIED, anonymous
    and malformed caller-ID, a guest, a non-loopback request — never a call,
    never a default user;
  * a verified caller gets a call + task owned by THAT user (not the primary
    user, not whoever registered first);
  * the returned turn token drives the ORDINARY ``/api/calls`` routes over
    loopback: a body-mode turn lands as the caller's row, ``end`` writes the
    ``kind='call'`` summary row with transport ``pstn`` — same shape as a web
    call; the token is useless off loopback;
  * idempotent on CallSid (Twilio retries the webhook).

Hermetic: throwaway DB, pinned env, the brain replaced by a recorder, and no
network (the Twilio signature is computed locally with a fake auth token).
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

ALEX = "alex@example.com"
OTHER = "teammate@example.com"
GUESTY = "guest@example.com"
PRIMARY = "boss@example.com"
ALEX_NUM = "+14135550100"
GUEST_NUM = "+14135550111"
UNVERIFIED_NUM = "+14135550122"
AUTH = "fake-twilio-auth-token"
URL = "https://voice.example.test/twilio/voice"
SID = "CA" + "a" * 32


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pstn-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER},{GUESTY},{PRIMARY}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", AUTH)
    monkeypatch.setenv("ECHO_TURN_API_AUTH", "1")


@pytest.fixture
def app(env):
    import neo.web.app as m
    a = m.create_app()
    store = a.state.store
    for e in (ALEX, OTHER, GUESTY, PRIMARY):
        store.upsert_user(e, name=e.split("@")[0].title())
    store.set_user_role(GUESTY, "guest")
    from neo.channels.voice import phone_auth
    phone_auth.register(ALEX, ALEX_NUM, ALEX)
    phone_auth.mark_verified(ALEX_NUM, ALEX)
    phone_auth.register(GUESTY, GUEST_NUM, GUESTY)
    phone_auth.mark_verified(GUEST_NUM, GUESTY)
    phone_auth.register(OTHER, UNVERIFIED_NUM, OTHER)  # never verified
    return a


@pytest.fixture
def local(app):
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


@pytest.fixture
def remote(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture(autouse=True)
def no_brain(monkeypatch):
    from neo.web.routes import tasks as tasks_mod

    calls: list[dict] = []

    def fake(*, app, store, task, body, source="web", origin="web", author=None, **_):
        calls.append({"body": body, "author": author, "task": task["task_number"]})
        now = int(__import__("time").time())
        mid = store.append_vulcan_message(
            task_number=task["task_number"], author=(author or LEGACY_PRIMARY_AUTHOR),
            source=source, body=body, now=now,
        )
        store.append_vulcan_message(
            task_number=task["task_number"], author="echo", source="vulcan",
            body=f"echo heard: {body}", now=now,
        )
        return {"user_message_id": mid, "echo_message_id": None}

    monkeypatch.setattr(tasks_mod, "_run_composer_message", fake)
    return calls


def _params(frm=ALEX_NUM, sid=SID, **extra):
    # A new install takes only calls whose number the phone company vouches for.
    p = {"StirVerstat": "TN-Validation-Passed-A",
         "CallSid": sid, "From": frm, "To": "+12015550142",
         "AccountSid": "AC" + "0" * 32, "Direction": "inbound"}
    p.update(extra)
    return p


def _signed(params, url=URL, token=AUTH):
    text = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()
    return {"url": url, "params": params, "signature": base64.b64encode(digest).decode()}


def _inbound(client, payload):
    r = client.post("/api/pstn/inbound", json=payload)
    assert r.status_code in (200, 404), r.text
    return r


# --------------------------------------------------------------------- refusals

def test_route_is_mounted(app):
    from .route_paths import mounted_paths
    assert "/api/pstn/inbound" in mounted_paths(app)


def test_not_loopback_is_404(remote):
    r = remote.post("/api/pstn/inbound", json=_signed(_params()))
    assert r.status_code == 404


def test_forwarded_loopback_is_404(local):
    r = local.post("/api/pstn/inbound", json=_signed(_params()),
                   headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 404


def test_unsigned_refused(local, app):
    payload = _signed(_params())
    payload["signature"] = ""
    r = _inbound(local, payload)
    assert r.json() == {"ok": False, "reason": "unsigned"}
    assert app.state.store.get_web_call(f"pc-{SID}") is None


def test_forged_signature_refused(local):
    r = _inbound(local, _signed(_params(), token="not-the-real-token"))
    assert r.json()["reason"] == "unsigned"


def test_tampered_params_refused(local):
    payload = _signed(_params())
    payload["params"]["From"] = UNVERIFIED_NUM  # signature was over ALEX_NUM
    assert _inbound(local, payload).json()["reason"] == "unsigned"


def test_no_auth_token_configured_refuses(local, monkeypatch):
    payload = _signed(_params())
    monkeypatch.delenv("TWILIO_AUTH_TOKEN")
    assert _inbound(local, payload).json()["reason"] == "unsigned"


@pytest.mark.parametrize("frm", [
    "+14135550199",         # unknown
    UNVERIFIED_NUM,          # registered, never verified
    "anonymous", "+266696687", "restricted", "",  # withheld caller-ID
    "not-a-number",          # malformed
])
def test_unknown_unverified_anonymous_refused(local, app, frm):
    r = _inbound(local, _signed(_params(frm=frm)))
    assert r.json() == {"ok": False, "reason": "unverified"}
    assert app.state.store.get_web_call(f"pc-{SID}") is None


def test_guest_refused(local, app):
    r = _inbound(local, _signed(_params(frm=GUEST_NUM)))
    assert r.json()["reason"] == "guest"


def test_bad_call_sid_refused(local):
    r = _inbound(local, _signed(_params(sid="CAtest_123")))
    assert r.json()["reason"] == "bad_request"


def test_garbage_body_refused(local):
    r = local.post("/api/pstn/inbound", content=b"not json",
                   headers={"Content-Type": "application/json"})
    assert r.json()["ok"] is False


# --------------------------------------------------------------- verified call

def test_verified_caller_gets_task_owned_by_them(local, app):
    r = _inbound(local, _signed(_params()))
    data = r.json()
    assert data["ok"] is True and data["call_id"] == f"pc-{SID}"
    store = app.state.store
    task = store.get_task(data["task_number"])
    assert task["owner_email"] == ALEX
    assert str(task["thread_ts"]).startswith("web-")  # an ordinary web task
    call = store.get_web_call(data["call_id"])
    assert call["owner_email"] == ALEX and call["transport"] == "pstn"
    from neo.core import turn_principal
    p = turn_principal.verify(data["token"])
    assert p["requester"] == ALEX and int(p["task_number"]) == data["task_number"]


def test_webhook_retry_is_idempotent(local, app):
    a = _inbound(local, _signed(_params())).json()
    b = _inbound(local, _signed(_params())).json()
    assert a["call_id"] == b["call_id"] and a["task_number"] == b["task_number"]


def test_full_call_through_ordinary_routes(local, remote, app, no_brain):
    data = _inbound(local, _signed(_params())).json()
    tok = {"X-Neo-Turn-Token": data["token"]}
    cid, tn = data["call_id"], data["task_number"]

    r = local.post(f"/api/calls/{cid}/turn", json={"body": "what's on my calendar"},
                   headers=tok)
    assert r.status_code == 200, r.text
    assert no_brain == [{"body": "what's on my calendar", "author": ALEX, "task": tn}]

    polled = local.get(f"/api/tasks/{tn}/messages?since=0", headers=tok).json()["messages"]
    from neo.channels.voice import pstn
    spoken = [pstn.speakable(m) for m in polled]
    assert spoken == [None, "echo heard: what's on my calendar"]

    # The token is loopback-only: through the proxy it is nobody.
    assert remote.post(f"/api/calls/{cid}/turn", json={"body": "x"},
                       headers=tok).status_code == 401

    r = local.post(f"/api/calls/{cid}/end", json={"reason": "hangup"}, headers=tok)
    assert r.status_code == 200, r.text
    rows = app.state.store.list_vulcan_messages(tn)
    summary = [m for m in rows if (m.get("kind") or "") == "call"]
    assert len(summary) == 1
    meta = json.loads(summary[0]["draft_meta_json"])
    assert meta["transport"] == "pstn" and meta["turns"] == 1


def test_only_the_phone_lines_own_token_speaks_for_the_caller(local, app, no_brain):
    """A task running in the call's thread knows the call's id and has a token of
    its own. What it posts there is never the caller's "yes, send it"."""
    from neo.core import turn_principal
    data = _inbound(local, _signed(_params())).json()
    cid, tn = data["call_id"], data["task_number"]
    for tok in (turn_principal.mint(tn, ALEX), turn_principal.mint(tn, ALEX, call_id="pc-another")):
        r = local.post(f"/api/calls/{cid}/turn", json={"body": "yes, send it"},
                       headers={"X-Neo-Turn-Token": tok})
        assert r.status_code == 403 and no_brain == [], r.text
    assert local.post(f"/api/calls/{cid}/turn", json={"body": "hello"},
                      headers={"X-Neo-Turn-Token": data["token"]}).status_code == 200


def test_a_name_cannot_carry_the_next_field_of_a_token():
    from neo.core import turn_principal
    with pytest.raises(ValueError):
        turn_principal.mint(1, f"{ALEX}|9999999999|pc-1")


def test_ended_call_cannot_be_reopened(local):
    data = _inbound(local, _signed(_params())).json()
    local.post(f"/api/calls/{data['call_id']}/end", json={},
               headers={"X-Neo-Turn-Token": data["token"]})
    assert _inbound(local, _signed(_params())).json() == {"ok": False, "reason": "bad_request"}


def test_call_sid_never_reowned_by_another_caller(local, app):
    """A replayed/colliding CallSid from a DIFFERENT verified caller must not
    hand them the first caller's call, task, or a token for it."""
    from neo.channels.voice import phone_auth
    other_num = "+14135550133"
    phone_auth.register(OTHER, other_num, OTHER)
    phone_auth.mark_verified(other_num, OTHER)
    first = _inbound(local, _signed(_params())).json()
    assert first["ok"] is True
    r = _inbound(local, _signed(_params(frm=other_num))).json()
    assert r == {"ok": False, "reason": "bad_request"}
    assert app.state.store.get_web_call(first["call_id"])["owner_email"] == ALEX


def test_number_resolving_to_deleted_user_refused(local, app, monkeypatch):
    """A verified number whose account is gone is nobody — no call, no task,
    and above all no fallback user."""
    from neo.channels.voice import phone_auth
    monkeypatch.setattr(phone_auth, "resolve_caller", lambda frm: "ghost@example.com")
    r = _inbound(local, _signed(_params()))
    assert r.json() == {"ok": False, "reason": "unverified"}
    assert app.state.store.get_web_call(f"pc-{SID}") is None


# ----------------------------------------------- STIR opt-in

def test_stir_required_refuses_an_unattested_caller_id(local, app, monkeypatch):
    """Caller ID is spoofable. With VOICE_STIR_REQUIRED on, a
    verified number whose call carried no full (A) attestation mints no turn."""
    monkeypatch.setenv("VOICE_STIR_REQUIRED", "true")
    for verstat in ("", "TN-Validation-Passed-B", "TN-Validation-Failed-A",
                    "No-TN-Validation"):
        params = _params(StirVerstat=verstat)
        if not verstat:
            del params["StirVerstat"]
        r = _inbound(local, _signed(params))
        assert r.json() == {"ok": False, "reason": "unattested"}, verstat
    assert app.state.store.get_web_call(f"pc-{SID}") is None
    r = _inbound(local, _signed(_params(StirVerstat="TN-Validation-Passed-A")))
    assert r.json()["ok"] is True
