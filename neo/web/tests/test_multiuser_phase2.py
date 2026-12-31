"""Multi-user phase 2: every resolution starts from the turn's requester.

Two people share one instance: OWNER (the primary user, super admin) and
MEMBER (a teammate the owner's task is shared with). The bug class these tests
pin: when the requester is unknown, the code used to answer as the instance
owner ("your last pick", the primary's device, the owner's mailbox, the
primary's reminders). A member's browser pane must
only ever run on the member's own devices.

The rule now:
  (a) device / pane / credential resolution comes from the requester; an
      unknown requester is REFUSED, never mapped to the primary user. The
      rollback switch NEO_PRINCIPAL_FAILOPEN=1 restores the old mapping.
  (b) wakes (reminders, detach finish-wakes, access-request and browser-wall
      wakes, auto-resumes) are authored by the typed non-human "reminder" and
      carry the ORIGINAL requester explicitly as the row's principal.
  (c) mail drafts, mail sends and calendar invites use the requester's own
      connection.

Neutral identities only. Paths are relative to __file__ (the promotion gate
runs this suite in a detached worktree).
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import tempfile
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

OWNER = "owner@example.com"
MEMBER = "member@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_PRIMARY_USER", OWNER)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    for k in ("NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN", "NEO_TURN_TOKEN",
              "ECHO_TURN_TOKEN", "NEO_REQUESTER", "ECHO_TURN_STORE_URL",
              "NEO_DETACH_FAKE_WAKE", "ECHO_TURN_TOKEN_ENFORCE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")


def _store(tmp_path, *, share: bool):
    from neo.core.storage import Store
    st = Store(tmp_path / "storage.db")
    tn, _ = st.get_or_create_task(
        thread_ts="web-a", session_uuid="u1", conversation_id=None,
        local_task_id="web-a", user_message="the owner's thread", now=1000,
        task_kind="dm_claude", owner_email=OWNER)
    st.add_invited_user(OWNER, role="super_admin")
    st.set_user_role(OWNER, "super_admin")
    st.add_invited_user(MEMBER, role="member")
    st.set_user_role(MEMBER, "member")
    if share:
        st.share_task(tn, MEMBER, shared_by=OWNER)
    return st, tn


# ---------------------------------------------------------------- (a) devices

@pytest.fixture()
def devices(monkeypatch):
    from neo.core import devices as dv
    importlib.reload(dv)
    monkeypatch.setattr(dv, "_primary", lambda: OWNER)
    return dv


def test_unknown_requester_sees_no_devices_not_the_primarys(devices):
    devices.upsert_device("dev-owner", label="owner-laptop", owner_email=OWNER)
    assert devices.visible_device_ids(OWNER) == {"dev-owner"}
    assert devices.visible_device_ids(MEMBER) == set()
    assert devices.visible_device_ids(None) == set(), \
        "an unknown requester must not inherit the primary user's devices"
    assert devices.visible_devices(None) == []


def test_runtime_for_unknown_requester_refuses(devices, monkeypatch):
    laptop = {"device_id": "dev-owner", "label": "owner-laptop", "cdp_url": "https://x",
              "bridge_ready": True, "owner_email": OWNER}
    asked: list = []

    def pick(who):
        asked.append(who)
        return laptop if who == OWNER else None

    monkeypatch.setattr(devices, "pick_device", pick)
    assert devices.runtime_for(None) is None
    assert OWNER not in asked, "runtime_for(None) must never pick as the primary"
    # the rollback switch restores the old single-tenant mapping
    monkeypatch.setenv("NEO_PRINCIPAL_FAILOPEN", "1")
    rt = devices.runtime_for(None)
    assert rt and rt["device_id"] == "dev-owner"


def test_wait_for_pinned_unknown_requester_never_polls_as_the_primary(devices, monkeypatch):
    d = {"device_id": "dev-owner", "label": "owner-laptop"}
    asked: list = []
    monkeypatch.setattr(devices, "_wait_for_pinned",
                        lambda who, did, dd, secs: asked.append(who) or dd)
    assert devices.wait_for_pinned(None, d, 5) is d
    assert asked == [], "no requester: no poll, least of all as the primary"
    assert devices.wait_for_pinned(MEMBER, d, 5) is d
    assert asked == [MEMBER]


@pytest.fixture()
def pane(monkeypatch, devices):
    from neo.web.routes import browser_session as bs

    def _dev(did, label, owner, seen):
        return {"device_id": did, "label": label, "cdp_url": f"https://{did}.test",
                "owner_email": owner, "user": owner, "online": True,
                "bridge_ready": True, "last_seen": seen}

    owner_laptop = _dev("dev-owner", "owner-laptop", OWNER, 5000)
    member_phone = _dev("dev-member", "member-desktop", MEMBER, 9000)
    fleet = {OWNER: [owner_laptop],
             # the owner SHARED the laptop with the member (a runtime grant)
             MEMBER: [owner_laptop, member_phone]}
    monkeypatch.setattr(devices, "visible_devices", lambda who: list(fleet.get(who or OWNER, [])))
    monkeypatch.setattr(bs, "_devices", lambda: devices)
    monkeypatch.setattr(bs, "_app_pinned_device", lambda p: "dev-owner")
    monkeypatch.setattr(bs, "_app_owner", lambda p: OWNER, raising=False)
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    yield bs
    bs._PANES.clear()
    bs._PANE_NOTES.clear()


def test_device_for_unknown_requester_refuses(pane):
    why: dict = {}
    assert pane._device_for(None, "auto", task_number=7, platform="portal", why=why) is None
    assert pane._device_for("", "auto", task_number=7) is None


def test_member_never_inherits_the_owners_app_pin(pane):
    why: dict = {}
    d = pane._device_for(MEMBER, "auto", task_number=7, platform="portal", why=why)
    assert why.get("source") != "app_pin", \
        "the owner's app-record pin is the OWNER's pick, not the member's"
    assert d and d["device_id"] == "dev-member"
    # the owner still gets their own pin
    why = {}
    d = pane._device_for(OWNER, "auto", task_number=7, platform="portal", why=why)
    assert d["device_id"] == "dev-owner" and why["source"] == "app_pin"


def test_cloud_browser_is_not_labelled_your_last_pick(pane):
    assert pane._auto_reason("vps", None) != "your last pick"
    assert "cloud" in pane._auto_reason("vps", None)


# ------------------------------------------------- (a) requesterless tokens

def test_requesterless_token_on_a_shared_task_is_nobody(tmp_path):
    from neo.web import turn_auth
    st, tn = _store(tmp_path, share=True)
    assert turn_auth._requesterless_identity(st, tn) is None


def test_requesterless_token_on_a_solo_task_is_the_owner(tmp_path):
    from neo.web import turn_auth
    st, tn = _store(tmp_path, share=False)
    assert turn_auth._requesterless_identity(st, tn) == OWNER


class _Req:
    def __init__(self, store, payload, token=None, path="/internal/turn/store"):
        from neo.core import turn_principal as tp
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.headers = {tp.HEADER: token} if token else {}
        self.url = types.SimpleNamespace(path=path)
        self._payload = payload

    async def json(self):
        return self._payload


def _ts_call(st, payload, token):
    from neo.web.routes import turn_store as R
    resp = asyncio.run(R.turn_store_call(_Req(st, payload, token)))
    if isinstance(resp, dict):
        return 200, resp
    return resp.status_code, json.loads(resp.body)


def test_turn_store_requesterless_reminder_on_shared_task_refused(tmp_path, monkeypatch):
    from neo.core import turn_principal as tp
    from neo.web.routes import turn_store as R
    monkeypatch.setattr(R, "_primary_email", lambda: "primary@example.com")
    st, tn = _store(tmp_path, share=True)
    code, out = _ts_call(st, {"cmd": "create_reminder", "text": "check back",
                              "next_at": 2000, "tz": "UTC", "now": 1500,
                              "task_number": tn}, tp.mint(tn, None))
    assert code == 403, out
    # and with no task named: still nobody's, never the primary user's
    code, out = _ts_call(st, {"cmd": "create_reminder", "text": "check back",
                              "next_at": 2000, "tz": "UTC", "now": 1500}, tp.mint(tn, None))
    assert code == 403, out
    assert st.list_reminders(user_email="primary@example.com") == []
    assert st.list_reminders(user_email=OWNER) == []


def test_turn_store_requesterless_reminder_on_solo_task_is_the_owners(tmp_path, monkeypatch):
    from neo.core import turn_principal as tp
    from neo.web.routes import turn_store as R
    monkeypatch.setattr(R, "_primary_email", lambda: "primary@example.com")
    st, tn = _store(tmp_path, share=False)
    code, out = _ts_call(st, {"cmd": "create_reminder", "text": "check back",
                              "next_at": 2000, "tz": "UTC", "now": 1500,
                              "task_number": tn}, tp.mint(tn, None))
    assert code == 200, out
    assert st.get_reminder(int(out["result"]))["user_email"] == OWNER


# ------------------------------------------------- (b) detach finish-wakes

def _fake_turn_store(monkeypatch, token_requester):
    booked: list = []
    mod = types.ModuleType("neo_turn_store")
    mod.principal = lambda: {"requester": token_requester, "task_number": 7}
    mod.turn_store = lambda: object()
    monkeypatch.setitem(sys.modules, "neo_turn_store", mod)
    from neo.core import reminders

    def schedule(store, **kw):
        booked.append(kw)
        return {"id": 41}

    monkeypatch.setattr(reminders, "schedule", schedule)
    return booked


def test_detach_wake_books_for_the_jobs_original_requester(monkeypatch):
    import detach
    booked = _fake_turn_store(monkeypatch, MEMBER)
    job = {"task_number": 7, "requester": MEMBER}
    assert detach._wake(job, "job finished", delay=30) == 41
    assert booked[0]["user_email"] == MEMBER
    assert booked[0]["audience"] == "agent"


def test_detach_wake_refuses_when_token_and_job_disagree(monkeypatch):
    import detach
    booked = _fake_turn_store(monkeypatch, OWNER)
    job = {"task_number": 7, "requester": MEMBER}
    assert detach._wake(job, "job finished", delay=30) is None
    assert booked == [], "a wake must never be booked for someone else"
    assert any("requester" in e for e in job.get("wake_errors", []))


# -------------------------------- (b) other wakes: typed author + principal

@pytest.fixture()
def composer(monkeypatch):
    from neo.web.routes import tasks as T
    calls: list = []
    monkeypatch.setattr(T, "_run_composer_message", lambda **kw: calls.append(kw) or {})
    return calls


def _app(st):
    return types.SimpleNamespace(state=types.SimpleNamespace(store=st))


def test_access_request_wake_is_reminder_authored_for_the_requester(tmp_path, composer, monkeypatch):
    from neo.web.routes import access_requests as AR
    fake = types.SimpleNamespace(has_requesting_task=lambda r: True,
                                 wake_body=lambda r: "your request was approved")
    monkeypatch.setattr(AR, "_ar", lambda: fake)
    st, tn = _store(tmp_path, share=True)
    for who in (MEMBER, OWNER):
        composer.clear()
        AR._wake(_app(st), st, {"task_number": tn, "requester": who})
        assert composer[0]["author"] == "reminder", "a wake is never a human author"
        assert composer[0]["principal"] == who


def test_browser_wall_wake_is_reminder_authored_for_the_requester(tmp_path, composer):
    from neo.web.routes import browser_session as bs
    st, tn = _store(tmp_path, share=True)
    assert bs._wake_thread(_app(st), tn, MEMBER, "the wall cleared")
    assert composer[0]["author"] == "reminder"
    assert composer[0]["principal"] == MEMBER


def test_signin_auto_resume_is_reminder_authored_for_the_tapper(tmp_path, composer):
    from neo.web.routes import browser_session as bs
    st, tn = _store(tmp_path, share=True)
    assert bs._auto_resume_task(_app(st), "Portal", tn, author=MEMBER)
    assert composer[0]["author"] == "reminder"
    assert composer[0]["principal"] == MEMBER


def test_secret_auto_resume_is_reminder_authored_for_the_submitter(tmp_path, composer):
    from neo.web.routes import api as A
    st, tn = _store(tmp_path, share=True)
    A._secret_auto_resume(_app(st), st, st.get_task(tn), "Portal key", MEMBER)
    assert composer[0]["author"] == "reminder"
    assert composer[0]["principal"] == MEMBER


def test_turn_requester_reads_the_wake_rows_principal(tmp_path):
    from neo.core import workspace_guard as wg
    st, tn = _store(tmp_path, share=True)
    st.append_vulcan_message(task_number=tn, author=OWNER, source="vulcan",
                             body="owner said hi", now=1100)
    st.append_vulcan_message(task_number=tn, author="reminder", source="vulcan",
                             body="wake: job finished", now=1200, principal=MEMBER)
    assert wg.turn_requester(st, st.get_task(tn)) == MEMBER


# ------------------------------------------------ (c) mailbox and calendar

@pytest.fixture()
def broker(tmp_path, monkeypatch):
    from neo.web.routes import broker as B
    st, tn = _store(tmp_path, share=True)
    asked: list = []
    tok = tmp_path / "ms_graph.json"
    tok.write_text("{}")

    def token_path(user, slug, **_k):
        asked.append(user)
        return tok

    class FakeGraph:
        def __init__(self, *a, **kw):
            self.d = {"id": "d1", "subject": "Re: x", "toRecipients": [], "ccRecipients": []}

        def create_draft(self, **_kw):
            return self.d

        def get_mail(self, _mid):
            return self.d

        def update_draft(self, *_a, **_k):
            return self.d

    _modswap(monkeypatch, "connections", types.SimpleNamespace(token_path=token_path))
    _modswap(monkeypatch, "ms_graph", types.SimpleNamespace(GraphClient=FakeGraph))
    return B, st, tn, asked


def _draft(B, st, tn, requester):
    from neo.core import turn_principal as tp
    req = _Req(st, {"task_number": tn, "message_id": "m1", "body": "hello"},
               token=tp.mint(tn, requester), path="/internal/broker/inbox-draft")
    resp = asyncio.run(B.broker_inbox_draft(req))
    return resp.status_code, json.loads(resp.body)


def test_broker_drafts_in_the_requesters_own_mailbox(broker):
    B, st, tn, asked = broker
    code, out = _draft(B, st, tn, MEMBER)
    assert asked == [MEMBER], "a member's draft must land in the member's mailbox"
    assert out.get("owner") == MEMBER


def test_broker_requesterless_on_shared_task_refused(broker):
    B, st, tn, asked = broker
    code, out = _draft(B, st, tn, None)
    assert code == 403 and asked == []


def test_draft_send_empty_sender_resolves_to_the_task_owner_not_none(monkeypatch):
    from neo.domain import draft_send as ds
    monkeypatch.setattr(ds, "assert_can_send", lambda *_a, **_k: None)
    seen: list = []
    monkeypatch.setattr(ds, "_send_email_reply", lambda meta: seen.append(meta))
    task = {"task_number": 7, "owner_email": MEMBER}
    draft = {"draft_meta_json": json.dumps({"type": "email_reply", "_sender_email": "",
                                            "to": ["x@example.org"], "body": "hi"})}
    ds.send_draft(task=task, draft=draft)
    assert seen and seen[0]["_sender_email"] == MEMBER


def test_gmail_client_with_no_sender_refuses(monkeypatch):
    from neo.domain import draft_send as ds
    touched: list = []
    fake = types.SimpleNamespace(
        flag_path=lambda u, s, **k: touched.append(("flag", u)) or None,
        token_path=lambda u, s, **k: touched.append(("token", u)) or Path("/nonexistent"),
        failopen_enabled=lambda: False,
        log_principal_failopen=lambda *a, **k: True)
    _modswap(monkeypatch, "connections", fake)
    with pytest.raises(ds.DraftSendError):
        ds._gmail_client({"_sender_email": ""}, "google_personal")
    assert touched == [], "no sender must never resolve the primary's Google token"


def test_delegated_mailbox_with_no_sender_refuses(monkeypatch):
    from neo.domain import draft_send as ds
    fake = types.SimpleNamespace(failopen_enabled=lambda: False,
                                 log_principal_failopen=lambda *a, **k: True)
    _modswap(monkeypatch, "connections", fake)
    with pytest.raises(ds.DraftSendError):
        ds._delegated_token_path({"_sender_email": ""})


def _cal_meta(sender, vp="teams"):
    return {"type": "calendar", "title": "Sync", "attendees": ["x@example.org"],
            "date": "2027-01-05", "time": "10:00", "video_provider": vp,
            "_sender_email": sender}


def test_calendar_invite_uses_the_senders_own_calendar(monkeypatch):
    from neo.domain import draft_send as ds
    made: list = []

    class FakeGraph:
        def __init__(self, token_path=None, **_k):
            made.append(token_path)

        def create_event(self, **_k):
            return {"id": "e1"}

    _modswap(monkeypatch, "ms_graph", types.SimpleNamespace(GraphClient=FakeGraph))
    monkeypatch.setattr(ds, "_delegated_token_path",
                        lambda meta: "/tokens/member.json" if meta["_sender_email"] == MEMBER else None)
    ds._send_calendar(_cal_meta(MEMBER))
    assert made == ["/tokens/member.json"], "a member's invite must come from the member's calendar"


def test_meet_invite_for_a_member_never_uses_the_primarys_google(monkeypatch):
    from neo.domain import draft_send as ds
    read: list = []
    monkeypatch.setattr(ds, "_create_google_meet_event",
                        lambda **kw: read.append(kw))
    with pytest.raises(ds.DraftSendError):
        ds._send_calendar(_cal_meta(MEMBER, vp="meet"))
    assert read == []
    ds._send_calendar(_cal_meta(OWNER, vp="meet"))
    assert len(read) == 1
