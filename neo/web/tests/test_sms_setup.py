"""Text Neo: one-tap SMS setup.

Pins:
  * THE MONEY RULE: no billable Twilio object is created without a recorded
    super-admin approval of the EXACT fee quote. Pending, declined, a tampered
    quote, an approval decided by a non-super-admin, or a card whose text
    names a different quote hash -> nothing created.
  * the fee quote (every one-time and monthly charge in USD, source + read
    date) is shown in /status and carried in the decision card's question;
  * idempotency: tapping twice files ONE card; advancing twice (or racing)
    creates ONE brand / ONE campaign; a crash mid-submit resumes from the
    saved SIDs; an existing brand is found, not re-created;
  * the inbound webhook: forged/missing signature refused; unknown or
    unverified sender -> no agent run; a verified sender's text becomes a turn
    in THEIR thread; a Twilio retry (same MessageSid) runs nothing twice;
  * no outbound text before the campaign is live; after, exactly one send
    through the transmit choke point, armed by the texter.

Hermetic: throwaway DB, a fake Twilio adapter, no network (the real adapter
and the real SMS wire both raise under pytest).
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

SUPER = "boss@example.com"
MEMBER = "alex@example.com"
STRANGER_NUM = "+14135550199"
ALEX_NUM = "+14135550100"
UNVERIFIED_NUM = "+14135550122"
NEO_NUM = "+14135550123"
AUTH = "fake-twilio-auth-token"
BASE = "https://neo.example.test"
HOOK = BASE + "/api/sms/inbound"

FACTS = {
    "org_legal_name": "Example Widgets LLC", "sms_brand_dba": "Widgets",
    "sms_business_phone": "+18005550100", "sms_address_street": "1 Main St, Suite 1",
    "sms_address_city": "Springfield", "sms_address_region": "ZZ",
    "sms_address_postal": "00000", "sms_website": "https://widgets.example",
    "sms_contact_title": "CEO", "sms_contact_phone": "+14135550100",
}


class FakeTwilio:
    """Records every call. Billable creates are counted separately."""

    def __init__(self):
        self.calls: list[str] = []
        self.brand = "PENDING"
        self.campaign = "IN_PROGRESS"
        self.existing_brand = ""
        self.fail_on: str = ""
        self.connected = True

    def _rec(self, name):
        self.calls.append(name)
        if self.fail_on == name:
            self.fail_on = ""
            raise ConnectionError("boom")

    def check(self, number):
        if not self.connected:
            return {"ok": False, "error": "Authenticate"}
        return {"ok": True, "number": number, "number_sid": "PN1", "sms_url": "https://demo.twilio.com/welcome/sms/reply"}

    def create_customer_profile(self, f):
        self._rec("customer_profile")
        assert f["ein"] == "12-3456789"
        return "BU_cp"

    def create_trust_product(self, f, cp):
        self._rec("trust_product")
        return "BU_tp"

    def find_brand(self, cp):
        return self.existing_brand

    def create_brand(self, cp, tp):
        self._rec("brand")
        return "BN1"

    def create_service(self, f, url):
        self._rec("service")
        self.webhook = url
        return "MG1"

    def attach_number(self, svc, pn):
        self._rec("attach")

    def find_campaign(self, svc):
        return ""

    def create_campaign(self, svc, brand, f):
        self._rec("campaign")
        return "QE1"

    def brand_status(self, sid):
        return {"status": self.brand, "reason": "EIN mismatch" if self.brand == "FAILED" else ""}

    def campaign_status(self, svc, sid):
        return {"status": self.campaign, "reason": "Opt-in unclear" if self.campaign == "FAILED" else ""}

    def billable(self):
        return [c for c in self.calls if c in ("brand", "campaign")]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "sms-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{SUPER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", AUTH)
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", NEO_NUM)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", BASE)
    monkeypatch.delenv("VULCAN_PUBLIC_URL_ALIASES", raising=False)


@pytest.fixture
def app(env):
    import neo.web.app as m
    a = m.create_app()
    store = a.state.store
    for e in (SUPER, MEMBER):
        store.upsert_user(e, name=e.split("@")[0].title() + " Person")
    store.set_user_role(SUPER, "super_admin")
    store.set_user_role(MEMBER, "member")
    from neo.channels.voice import phone_auth
    phone_auth.register(MEMBER, ALEX_NUM, MEMBER)
    phone_auth.mark_verified(ALEX_NUM, MEMBER)
    phone_auth.register(MEMBER, UNVERIFIED_NUM, MEMBER)  # never verified
    return a


@pytest.fixture
def fake(monkeypatch):
    from neo.domain import sms_setup as ss
    f = FakeTwilio()
    monkeypatch.setattr(ss, "_adapter_factory", lambda: f)
    ss._conn_cache.update(at=0.0, result=None)
    return f


@pytest.fixture(autouse=True)
def rings(monkeypatch):
    """No real email/Slack/push from a notify path, ever."""
    from neo.core import notify_user
    got: list = []
    monkeypatch.setattr(notify_user, "notify_request",
                        lambda store, **kw: got.append(("request", kw["to_email"])) or [])
    monkeypatch.setattr(notify_user, "persist_inapp",
                        lambda store, **kw: got.append(("bell", kw["to_email"], kw["title"])) or True)
    return got


@pytest.fixture
def no_brain(monkeypatch):
    from neo.web.routes import tasks as tasks_mod
    calls: list[dict] = []

    def fake(*, app, store, task, body, source="web", origin="web", author=None, **_):
        calls.append({"body": body, "author": author, "task": task["task_number"],
                      "origin": origin})
        now = int(__import__("time").time())
        mid = store.append_vulcan_message(task_number=task["task_number"],
                                          author=author, source=source, body=body, now=now)
        return {"user_message_id": mid, "echo_message_id": None}

    monkeypatch.setattr(tasks_mod, "_run_composer_message", fake)
    return calls


def _store(app):
    s = app.state.store
    return s._base if hasattr(s, "_base") else s


def _set_facts(**extra):
    from neo.core import org_config
    org_config.set_many({**FACTS, **extra}, by=SUPER)


def _approve(clicker=SUPER):
    from neo.domain import access_requests as ar, sms_setup as ss
    rid = ss.load()["data"]["request_id"]
    return ar.decide(rid, clicker=clicker, decision="approve")


# ------------------------------------------------------------------ the quote

def test_status_shows_connected_with_fee_quote(app, fake):
    from neo.domain import sms_setup as ss
    st = ss.status(SUPER)
    assert st["state"] == "connected"
    q = st["quote"]
    labels = {f["id"]: f["usd"] for f in q["one_time"] + q["monthly"] + q["usage"]}
    assert labels == {"brand_registration": 4.50, "campaign_vetting": 15.00,
                      "campaign_monthly": 1.50, "per_message": 0.0083}
    assert q["one_time_total"] == 19.50 and q["monthly_total"] == 1.50
    assert q["currency"] == "USD" and q["read_on"] == ss.FEES_READ_ON and q["sources"]
    assert "published" in q["source"]


def test_not_connected_without_credentials(app, monkeypatch):
    from neo.domain import sms_setup as ss
    monkeypatch.setattr(ss, "_adapter_factory", lambda: None)
    ss._conn_cache.update(at=0.0, result=None)
    assert ss.status(SUPER)["state"] == "not_connected"
    with pytest.raises(ss.SmsSetupError) as e:
        ss.turn_on(_store(app), SUPER, {})
    assert e.value.code == "not_connected"


def test_missing_facts_ask_only_for_those_and_never_invent_ein(app, fake):
    from neo.domain import sms_setup as ss
    _set_facts()
    st = ss.turn_on(_store(app), SUPER, {})
    assert st["state"] == "needs_registration"
    assert [m["key"] for m in st["missing"]] == ["sms_ein"]
    assert "sms_ein" not in st["facts"]
    assert fake.calls == [] and ss.load()["data"].get("request_id") in (None, "")
    with pytest.raises(ss.SmsSetupError) as e:
        ss.turn_on(_store(app), SUPER, {"sms_ein": "123"})
    assert e.value.code == "bad_ein"


def test_turn_on_files_one_decision_card_with_the_exact_quote(app, fake, rings):
    from neo.domain import access_requests as ar, sms_setup as ss
    _set_facts()
    st = ss.turn_on(_store(app), SUPER, {"sms_ein": "123456789"})
    assert st["state"] == "awaiting_approval"
    data = ss.load()["data"]
    req = ar.get(data["request_id"])
    assert req["resource"] == "decision" and req["owner"] == SUPER and req["status"] == "pending"
    q = req["reason"]
    for needle in ("$4.50", "$15.00", "$1.50/month", "$0.0083", "$19.50",
                   ss.FEES_READ_ON, f"[quote {data['quote_hash'][:12]}]"):
        assert needle in q, needle
    assert st["quote"]["hash"] == data["quote_hash"][:12]
    assert ("request", SUPER) in rings
    # tapping again: same quote -> the same card, not a second one
    again = ss.turn_on(_store(app), SUPER, {})
    assert ss.load()["data"]["request_id"] == data["request_id"]
    assert again["state"] == "awaiting_approval"
    assert fake.calls == []  # NOTHING created at Twilio by the tap


def test_member_cannot_turn_on(app, fake):
    from neo.domain import sms_setup as ss
    with pytest.raises(ss.SmsSetupError) as e:
        ss.turn_on(_store(app), MEMBER, {})
    assert e.value.status == 403


# ------------------------------------------------------------ the approval gate

def _to_awaiting(app):
    from neo.domain import sms_setup as ss
    _set_facts(sms_ein="12-3456789")
    assert ss.turn_on(_store(app), SUPER, {})["state"] == "awaiting_approval"


def test_no_submit_without_approval(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    for _ in range(3):
        assert ss.advance(_store(app)) == "awaiting_approval"
    assert fake.calls == []


def test_declined_goes_back_and_creates_nothing(app, fake):
    from neo.domain import access_requests as ar, sms_setup as ss
    _to_awaiting(app)
    ar.decide(ss.load()["data"]["request_id"], clicker=SUPER, decision="deny")
    assert ss.advance(_store(app)) == "needs_registration"
    assert fake.calls == []


def test_tampered_quote_voids_the_approval(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    row = ss.load()
    data = dict(row["data"])
    data["quote"] = {**data["quote"], "one_time_total": 99.0}  # not what was approved
    ss._cas(row, "awaiting_approval", data)
    assert ss.advance(_store(app)) == "awaiting_approval"
    assert fake.calls == []


def test_fee_change_in_code_voids_the_approval(app, fake, monkeypatch):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    monkeypatch.setattr(ss, "FEE_CAMPAIGN_VETTING", {**ss.FEE_CAMPAIGN_VETTING, "usd": 20.0})
    assert ss.advance(_store(app)) == "awaiting_approval"
    assert fake.calls == []


def test_approval_must_name_the_same_quote_hash(app, fake):
    from neo.domain import access_requests as ar, sms_setup as ss
    _to_awaiting(app)
    # an approved decision card about something else is not this approval
    other = ar.create(_store(app), requester=SUPER, task_number=0, resource="decision",
                      owner_hint=SUPER, question="Approve lunch?", allow_self=True)
    ar.decide(other["id"], clicker=SUPER, decision="approve")
    row = ss.load()
    ss._cas(row, "awaiting_approval", {**row["data"], "request_id": other["id"]})
    assert ss.advance(_store(app)) == "awaiting_approval"
    assert fake.calls == []


def test_approval_by_a_demoted_admin_does_not_count(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    _store(app).set_user_role(SUPER, "member")
    assert ss.advance(_store(app)) == "awaiting_approval"
    assert fake.calls == []


# ------------------------------------------------------- submit + idempotency

def test_approved_submits_once_then_goes_live(app, fake, rings):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    assert ss.advance(_store(app)) == "submitted"
    assert fake.calls == ["customer_profile", "trust_product", "brand", "service", "attach"]
    assert fake.webhook == HOOK
    # a second tick (or a second tap) creates nothing new
    assert ss.advance(_store(app)) == "submitted"
    ss.turn_on(_store(app), SUPER, {})
    assert fake.billable() == ["brand"]
    # brand approved -> campaign created ONCE
    fake.brand = "APPROVED"
    _expire_poll()
    assert ss.advance(_store(app)) == "submitted"
    _expire_poll()
    ss.advance(_store(app))
    assert fake.billable() == ["brand", "campaign"]
    fake.campaign = "VERIFIED"
    _expire_poll()
    assert ss.advance(_store(app)) == "live"
    assert ss.replies_enabled() and ss.messaging_service_sid() == "MG1"
    assert any(r[0] == "bell" and r[2] == "Texting is live" for r in rings)
    assert fake.billable() == ["brand", "campaign"]


def _expire_poll():
    from neo.domain import sms_setup as ss
    row = ss.load()
    ss._cas(row, row["state"], {**row["data"], "last_poll": 0})


def test_crash_mid_submit_resumes_without_repaying(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    fake.fail_on = "service"
    assert ss.advance(_store(app)) == "submitting"
    assert ss.advance(_store(app)) == "submitted"
    assert fake.calls.count("brand") == 1 and fake.calls.count("customer_profile") == 1


def test_existing_brand_is_found_not_recreated(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    fake.existing_brand = "BN_already"
    ss.advance(_store(app))
    assert "brand" not in fake.calls
    assert ss.load()["data"]["sids"]["brand"] == "BN_already"


def test_lost_race_claims_submit_once(app, fake):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    stale = ss.load()
    assert ss._cas(stale, "submitting", stale["data"]) is not None
    assert ss._cas(stale, "submitting", stale["data"]) is None  # second claimant loses


def test_rejected_campaign_shows_reason(app, fake, rings):
    from neo.domain import sms_setup as ss
    _to_awaiting(app)
    _approve()
    ss.advance(_store(app))
    fake.brand = "APPROVED"
    _expire_poll(); ss.advance(_store(app))
    fake.campaign = "FAILED"
    _expire_poll()
    assert ss.advance(_store(app)) == "rejected"
    st = ss.status(SUPER)
    assert st["state"] == "rejected" and st["reason"] == "Opt-in unclear"
    assert not ss.replies_enabled()
    # resubmitting re-quotes WITHOUT the brand fee (the brand was accepted)
    st = ss.turn_on(_store(app), SUPER, {})
    assert st["state"] == "awaiting_approval"
    assert [f["id"] for f in st["quote"]["one_time"]] == ["campaign_vetting"]


# ------------------------------------------------------------------- HTTP

def _sign(params, url=HOOK, token=AUTH):
    from neo.domain import sms_setup as ss
    return ss.compute_signature(token, url, params)


def _sms(sid="SM" + "a" * 32, frm=ALEX_NUM, body="what's on my calendar?"):
    return {"MessageSid": sid, "From": frm, "To": NEO_NUM, "Body": body,
            "AccountSid": "AC" + "0" * 32}


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://neo.example.test")


@pytest.fixture
def relays(monkeypatch):
    from neo.web.routes import sms as sms_mod
    got = []

    async def rec(app, tn, after, email, to):
        got.append((tn, email, to))
    monkeypatch.setattr(sms_mod, "_relay_reply", rec)
    return got


def test_signature_matches_twilio_reference():
    tw = pytest.importorskip("twilio.request_validator")
    from neo.domain import sms_setup as ss
    p = _sms()
    assert ss.compute_signature(AUTH, HOOK, p) == \
        tw.RequestValidator(AUTH).compute_signature(HOOK, p)


@pytest.mark.parametrize("sig", ["", "forged", None])
def test_inbound_refuses_bad_signature(client, no_brain, relays, sig):
    p = _sms()
    headers = {"X-Twilio-Signature": sig} if sig is not None else {}
    r = client.post("/api/sms/inbound", data=p, headers=headers)
    assert r.status_code == 403
    assert no_brain == [] and relays == []


def test_inbound_signed_with_other_token_refused(client, no_brain):
    p = _sms()
    r = client.post("/api/sms/inbound", data=p,
                    headers={"X-Twilio-Signature": _sign(p, token="not-the-token")})
    assert r.status_code == 403 and no_brain == []


@pytest.mark.parametrize("frm", [STRANGER_NUM, UNVERIFIED_NUM, "", "anonymous"])
def test_unknown_sender_gets_no_agent_run(client, no_brain, relays, frm):
    p = _sms(frm=frm)
    r = client.post("/api/sms/inbound", data=p, headers={"X-Twilio-Signature": _sign(p)})
    assert r.status_code == 200 and "<Response/>" in r.text
    assert no_brain == [] and relays == []


def test_verified_sender_text_becomes_their_task_once(client, app, no_brain, relays):
    p = _sms()
    h = {"X-Twilio-Signature": _sign(p)}
    r = client.post("/api/sms/inbound", data=p, headers=h)
    assert r.status_code == 200 and "<Response/>" in r.text
    assert len(no_brain) == 1
    call = no_brain[0]
    assert call["author"] == MEMBER and call["body"] == "what's on my calendar?"
    task = _store(app).get_task(call["task"])
    assert (task.get("owner_email") or "").lower() == MEMBER
    # Twilio retry, same MessageSid: nothing runs twice
    client.post("/api/sms/inbound", data=p, headers=h)
    assert len(no_brain) == 1
    # the next text continues the same thread
    p2 = _sms(sid="SM" + "b" * 32, body="and tomorrow?")
    client.post("/api/sms/inbound", data=p2, headers={"X-Twilio-Signature": _sign(p2)})
    assert len(no_brain) == 2 and no_brain[1]["task"] == call["task"]
    assert relays and relays[0][1] == MEMBER and relays[0][2] == ALEX_NUM


def test_stop_keyword_runs_nothing(client, no_brain):
    p = _sms(body="STOP")
    client.post("/api/sms/inbound", data=p, headers={"X-Twilio-Signature": _sign(p)})
    assert no_brain == []


def test_status_and_turn_on_routes_gate(client, app, fake, monkeypatch):
    from neo.web.routes import sms as sms_mod
    assert client.get("/api/sms/status").status_code == 401
    member = {"email": MEMBER, "role": "member"}
    monkeypatch.setattr(sms_mod, "_user_from_session", lambda _r: member)
    st = client.get("/api/sms/status").json()
    assert st["state"] == "connected" and st["can_manage"] is False
    assert client.post("/api/sms/turn-on", json={}).status_code == 403
    turn = {"email": SUPER, "role": "super_admin", "provider": "turn-token"}
    monkeypatch.setattr(sms_mod, "_user_from_session", lambda _r: turn)
    r = client.post("/api/sms/turn-on", json={})
    assert r.status_code == 403 and r.json()["error"] == "human_only"
    monkeypatch.setattr(sms_mod, "_user_from_session", lambda _r: {"email": SUPER})
    _set_facts()
    r = client.post("/api/sms/turn-on", json={"fields": {"sms_ein": "12-3456789"}})
    assert r.status_code == 200 and r.json()["state"] == "awaiting_approval"
    assert fake.calls == []


# ------------------------------------------------------------- outbound gate

def _relay(app, monkeypatch, *, live: bool):
    from neo.core import transmit
    from neo.domain import sms_setup as ss
    from neo.web.routes import sms as sms_mod
    monkeypatch.setattr(sms_mod, "RELAY_FIRST_WAIT", 0)
    monkeypatch.setattr(sms_mod, "RELAY_POLL", 0)
    sent = []
    monkeypatch.setattr(transmit, "_twilio_sms_wire", lambda **kw: sent.append(kw) or "SM1")
    if live:
        row = ss.load()
        ss._cas(row, "live", {**row["data"], "sids": {"service": "MG1"}})
    store = app.state.store
    from neo.web.routes.tasks import create_web_task
    tn = create_web_task(store, MEMBER, origin="sms")
    mid = store.append_vulcan_message(task_number=tn, author=MEMBER, source="vulcan",
                                      body="hi", now=1)
    store.append_vulcan_message(task_number=tn, author="echo", source="vulcan",
                                body="Your 2pm moved to 3pm.\n[TOOLS: calendar]", now=2)
    asyncio.run(sms_mod._relay_reply(app, tn, mid, MEMBER, ALEX_NUM))
    return sent


def test_no_outbound_before_live(app, monkeypatch):
    assert _relay(app, monkeypatch, live=False) == []


def test_live_reply_goes_through_transmit_once(app, monkeypatch):
    sent = _relay(app, monkeypatch, live=True)
    assert len(sent) == 1
    s = sent[0]
    assert s["to"] == ALEX_NUM and s["messaging_service_sid"] == "MG1"
    assert s["body"] == "Your 2pm moved to 3pm."  # trailer markers stripped


def test_real_wires_refuse_under_pytest():
    from neo.core import transmit
    from neo.domain import sms_setup as ss
    with pytest.raises(RuntimeError):
        transmit._twilio_sms_wire(account_sid="AC", auth_token="x",
                                  messaging_service_sid="MG", to="+1", body="b", timeout=1)
    with pytest.raises(RuntimeError):
        ss._http("POST", "https://messaging.twilio.com/v1/Services", "AC", "x", {})
