"""Access requests.

A blocked turn asks the resource's OWNER; the card lands in the owner's own
thread; only the owner's tap grants (run-only or standing); the requesting task
is woken on approve and told on deny; run-only grants expire and only ever
revoke a share the request itself created.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "owner@example.com"
SUPER = "boss@example.com"
ASKER = "personal@example.com"
STRANGER = "stranger@example.com"
TASK = 12

APP = {"slug": "money_reader", "display_name": "Money Reader",
       "kind": "browser_session", "identity_mode": "personal",
       "login_url": "https://money.example.com/login"}


class FakeStore:
    def __init__(self):
        self.tasks: dict[int, dict] = {TASK: {"task_number": TASK, "owner_email": OWNER}}
        self.msgs: list[dict] = []
        self._n = 9000

    def get_or_create_task(self, *, thread_ts, owner_email, now, **_kw):
        for t in self.tasks.values():
            if t.get("thread_ts") == thread_ts:
                return t["task_number"], False
        self._n += 1
        self.tasks[self._n] = {"task_number": self._n, "owner_email": owner_email,
                               "thread_ts": thread_ts}
        return self._n, True

    def get_task(self, n):
        return self.tasks.get(int(n))

    def append_vulcan_message(self, *, task_number, **kw):
        self.msgs.append({"task_number": task_number, **kw})
        return len(self.msgs)

    def get_vulcan_draft(self, task_number, draft_id):
        for m in reversed(self.msgs):
            if m["task_number"] == task_number and m.get("draft_id") == draft_id:
                return m
        return None

    def update_vulcan_draft(self, task_number, draft_id, *, draft_meta_json=None, **_k):
        d = self.get_vulcan_draft(task_number, draft_id)
        if d and draft_meta_json is not None:
            d["draft_meta_json"] = draft_meta_json
        return bool(d)

    def bodies(self, task_number):
        return [m.get("body", "") for m in self.msgs if m["task_number"] == task_number]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.delenv("NEO_ACCESS_RUN_GRANT_SECS", raising=False)
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    monkeypatch.setattr(oa, "_role_of",
                        lambda e: "super_admin" if (e or "").lower() == SUPER else "member")
    oa.add_app(dict(APP), created_by=OWNER)
    from neo.core import devices as dv
    dv.upsert_device("mini", label="Mac mini", owner_email=OWNER)
    dv.upsert_device("air", label="MacBook Air", owner_email=OWNER)
    from neo.domain import access_requests as ar
    return oa, dv, ar, FakeStore()


def _file(ar, store, **kw):
    rings = []
    args = dict(requester=ASKER, task_number=TASK, resource="app",
                rid="money_reader", reason="sync data for task 12")
    args.update(kw)
    row = ar.create(store, notify=lambda r, m: rings.append((r["owner"], m)), **args)
    return row, rings


def test_card_goes_to_owner_own_thread_and_rings_owner(env):
    oa, dv, ar, store = env
    row, rings = _file(ar, store, owner_hint=STRANGER)  # body can't redirect the owner
    assert row["owner"] == OWNER and row["status"] == "pending"
    inbox = store.get_task(row["inbox_task"])
    assert inbox["owner_email"] == OWNER and row["inbox_task"] != TASK
    card = json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])
    assert card["type"] == "access_request" and card["requester"] == ASKER
    assert card["task_number"] == TASK and card["request_id"] == row["id"]
    assert rings and rings[0][0] == OWNER
    assert any(OWNER in b for b in store.bodies(TASK)), "requesting thread is told who was asked"
    # a second request from the same owner reuses their one inbox thread
    oa.add_app({**APP, "slug": "other_app"}, created_by=OWNER)
    row2, _ = _file(ar, store, rid="other_app")
    assert row2["inbox_task"] == row["inbox_task"]


def test_no_grant_without_a_tap(env):
    oa, dv, ar, store = env
    _file(ar, store)
    assert ASKER not in oa.list_shares("money_reader")


def test_duplicate_and_already_and_bad_input(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    dup, rings = _file(ar, store)
    assert dup["id"] == row["id"] and dup.get("duplicate") and not rings
    with pytest.raises(ar.AccessRequestError) as e:
        _file(ar, store, requester=OWNER)
    assert e.value.code == "already_owner"
    with pytest.raises(ar.AccessRequestError) as e:
        _file(ar, store, rid="nope")
    assert e.value.status == 404
    with pytest.raises(ar.AccessRequestError):
        _file(ar, store, resource="group")
    oa.share_app("money_reader", STRANGER, actor=OWNER)
    out, _ = _file(ar, store, requester=STRANGER)
    assert out.get("already") is True


@pytest.mark.parametrize("who", [SUPER, ASKER, STRANGER, None, ""])
def test_only_the_owner_decides(env, who):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    for d in ("approve", "deny"):
        with pytest.raises(ar.AccessRequestError):
            ar.decide(row["id"], clicker=who, decision=d)
    assert ASKER not in oa.list_shares("money_reader")
    assert ar.get(row["id"])["status"] == "pending"


def test_approve_run_grants_wakes_once_then_expires(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", scope="run", now=1000)
    assert out["status"] == "approved" and out["granted_new"] == 1
    assert out["expires_at"] == 1000 + ar.run_grant_secs()
    assert ASKER in oa.list_shares("money_reader")
    woke = []
    r = ar.sweep(store, wake=lambda x: woke.append(x) or True, now=1001)
    assert r["woken"] == 1 and woke[0]["task_number"] == TASK
    assert "Access approved" in ar.wake_body(woke[0])
    card = json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])
    assert card.get("sent") and card["decision"] == "approved"
    ar.sweep(store, wake=lambda x: woke.append(x) or True, now=1002)
    assert len(woke) == 1, "a wake fires once"
    ar.sweep(store, wake=lambda x: True, now=1000 + ar.run_grant_secs())
    assert ASKER not in oa.list_shares("money_reader"), "run-only grant revoked at expiry"
    assert any("has ended" in b for b in store.bodies(TASK))


def test_failed_wake_retries(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    ar.decide(row["id"], clicker=OWNER, decision="approve")
    assert ar.sweep(store, wake=lambda x: False)["woken"] == 0
    assert ar.sweep(store, wake=lambda x: True)["woken"] == 1


def test_standing_share_never_expires(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store, scope="run")
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", scope="standing", now=10)
    assert out["scope"] == "standing" and out["expires_at"] is None
    ar.sweep(store, wake=lambda x: True, now=10 ** 10)
    assert ASKER in oa.list_shares("money_reader")


def test_run_approval_never_revokes_a_share_it_did_not_create(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    oa.share_app("money_reader", ASKER, actor=OWNER)  # shared meanwhile, standing
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", scope="run", now=5)
    assert out["granted_new"] == 0
    ar.sweep(store, wake=lambda x: True, now=10 ** 10)
    assert ASKER in oa.list_shares("money_reader")


def test_deny_posts_refusal_and_never_wakes(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    ar.decide(row["id"], clicker=OWNER, decision="deny")
    woke = []
    r = ar.sweep(store, wake=lambda x: woke.append(x) or True)
    assert r["denied"] == 1 and not woke
    assert any("Access denied" in b for b in store.bodies(TASK))
    assert ASKER not in oa.list_shares("money_reader")
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(row["id"], clicker=OWNER, decision="approve")
    assert e.value.code == "already_decided"


def test_device_by_owner_and_label(env):
    oa, dv, ar, store = env
    with pytest.raises(ar.AccessRequestError) as e:
        _file(ar, store, resource="device", rid="", owner_hint=OWNER)
    assert e.value.code == "device_ambiguous" and "Mac mini" in e.value.extra["labels"]
    row, _ = _file(ar, store, resource="device", rid="", owner_hint=OWNER, label="mac mini")
    assert row["rid"] == "mini" and row["owner"] == OWNER
    ar.decide(row["id"], clicker=OWNER, decision="approve", scope="standing")
    assert [s["email"] for s in dv.list_shares("mini")] == [ASKER]
    assert "mini" in dv.visible_device_ids(ASKER)


def test_device_run_grant_expires(env):
    oa, dv, ar, store = env
    row, _ = _file(ar, store, resource="device", rid="air")
    ar.decide(row["id"], clicker=OWNER, decision="approve", now=100)
    ar.sweep(store, wake=lambda x: True, now=100 + ar.run_grant_secs())
    assert dv.list_shares("air") == []


def test_pending_cap(env, monkeypatch):
    oa, dv, ar, store = env
    monkeypatch.setattr(ar, "MAX_PENDING_PER_REQUESTER", 1)
    _file(ar, store)
    oa.add_app({**APP, "slug": "other_app"}, created_by=OWNER)
    with pytest.raises(ar.AccessRequestError) as e:
        _file(ar, store, rid="other_app")
    assert e.value.status == 429


def test_list_is_scoped(env):
    oa, dv, ar, store = env
    _file(ar, store)
    assert len(ar.list_for(ASKER)) == 1 and len(ar.list_for(OWNER)) == 1
    assert ar.list_for(STRANGER) == []


def test_draft_send_approves_only_as_owner(env, monkeypatch):
    oa, dv, ar, store = env
    from neo.domain import draft_send as ds
    monkeypatch.setattr(ds, "assert_can_send", lambda *_a, **_k: None)
    row, _ = _file(ar, store)
    meta = json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])
    task = {"task_number": row["inbox_task"], "owner_email": OWNER}
    draft = {"draft_meta_json": json.dumps(meta)}
    for who in (None, ASKER, SUPER):
        with pytest.raises(ds.DraftSendError):
            ds.send_draft(task=task, draft=draft, sender_email=who)
    assert ASKER not in oa.list_shares("money_reader")
    ds.send_draft(task=task, draft=draft, sender_email=OWNER)
    assert ASKER in oa.list_shares("money_reader")
    assert ar.get(row["id"])["scope"] == "run"


def _client(monkeypatch, user, store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import access_requests as route
    monkeypatch.setattr(route, "_user_from_session", lambda _r: user)
    app = FastAPI()
    app.state.store = store
    route.register_router(app)
    return TestClient(app)


def test_route_turn_token_files_for_its_own_task_and_cannot_decide(env, monkeypatch):
    oa, dv, ar, store = env
    from neo.web.turn_auth import INJECTED_MARK
    import neo.core.notify_user as nu
    monkeypatch.setattr(nu, "notify_approval", lambda *a, **k: True)
    turn = {"email": ASKER, "provider": "turn-token", INJECTED_MARK: TASK}
    c = _client(monkeypatch, turn, store)
    r = c.post("/api/access-requests", json={
        "resource": "app", "id": "money_reader", "task_number": 1, "reason": "x"})
    assert r.status_code == 200, r.text
    rid = r.json()["request_id"]
    assert ar.get(rid)["task_number"] == TASK, "task comes from the token, not the body"
    assert ar.get(rid)["requester"] == ASKER
    r = c.post(f"/api/access-requests/{rid}/decide", json={"decision": "approve"})
    assert r.status_code == 403
    assert ASKER not in oa.list_shares("money_reader")


def test_route_owner_session_decides_and_wakes(env, monkeypatch):
    oa, dv, ar, store = env
    row, _ = _file(ar, store)
    from neo.web.routes import access_requests as route
    woke = []
    monkeypatch.setattr(route, "_wake", lambda app, s, r: woke.append(r) or True)
    c = _client(monkeypatch, {"email": OWNER, "provider": "google"}, store)
    r = c.post(f"/api/access-requests/{row['id']}/decide",
               json={"decision": "approve", "scope": "standing"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    assert woke and woke[0]["id"] == row["id"], "decision wakes the task right away"
    assert ASKER in oa.list_shares("money_reader")


def test_app_runner_refusal_points_at_access_requests():
    src = (_ROOT / "neo/domain/app_runner.py").read_text()
    assert "access_request.md" in src and "is not shared with" in src


def test_card_policy_and_index():
    from neo.core import shared_prompts as sp
    body = sp.card_policy("access_request")
    assert "/api/access-requests" in body and "switch logins" in body
    assert "access_request.md" in sp.CARD_POLICY_INDEX


# ===========================================================================
# Cross-user requests (Avery): app co-ownership, thread,
# vault entry, a free-form DECISION from a named org member, bundles, and the
# recipient hearing about it on every channel they have switched on.
# ===========================================================================

PRIMARY = "primary@example.com"
OUTSIDER = "mailbox1013@mail.example"
GUEST = "guest@example.com"
THREAD = 77
SECRET = "hunter2-never-shown"


class XStore(FakeStore):
    """FakeStore + thread shares, user settings and bell rows."""

    def __init__(self):
        super().__init__()
        self.tasks[THREAD] = {"task_number": THREAD, "owner_email": OWNER,
                              "title": "Website rollout"}
        self.shares: set = set()
        self.settings: dict = {}
        self.bell: list[dict] = []

    def task_shared_with(self, n, email):
        return (int(n), email) in self.shares

    def share_task(self, n, email, *, shared_by=None, via="manual", **_k):
        self.shares.add((int(n), email))
        return True

    def get_user_settings(self, email):
        return self.settings.get(email, {})

    def add_notification(self, **kw):
        self.bell.append(kw)
        return len(self.bell)


@pytest.fixture()
def xenv(env, monkeypatch):
    oa, dv, ar, _ = env
    roles = {SUPER: "super_admin", OWNER: "member", ASKER: "member", PRIMARY: "member",
             STRANGER: "member", GUEST: "guest"}
    monkeypatch.setattr(oa, "_role_of", lambda e: roles.get((e or "").lower()))
    import types
    entries = {"v1": {"id": "v1", "label": "Google Admin", "kind": "login",
                      "owner": OWNER, "username": "admin@x", "password": SECRET}}

    def safe(eid):
        e = entries.get(str(eid))
        return None if e is None else {k: v for k, v in e.items() if k != "password"}

    fake_vault = types.SimpleNamespace(
        get_entry_safe=safe,
        list_entries=lambda owner=None, owner_is_primary=False: [
            safe(i) for i, e in entries.items() if e["owner"] == owner])
    monkeypatch.setattr(ar, "_vault", lambda: fake_vault)
    monkeypatch.setattr(ar, "_is_primary", lambda e: False)
    return oa, dv, ar, XStore()


def _xfile(ar, store, **kw):
    rings = []
    args = dict(requester=ASKER, task_number=TASK, reason="unblocks task 12")
    args.update(kw)
    row = ar.create(store, notify=lambda r, m: rings.append((r["owner"], m)), **args)
    return row, rings


def _meta(store, row):
    return json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])


# --- app_owner --------------------------------------------------------------

def test_app_owner_grants_co_ownership_and_view(xenv):
    oa, dv, ar, store = xenv
    row, rings = _xfile(ar, store, resource="app_owner", rid="money_reader")
    assert row["owner"] == OWNER and rings[0][0] == OWNER
    assert _meta(store, row)["items"][0]["resource"] == "app_owner"
    assert ASKER not in oa.list_owners("money_reader"), "no grant without a tap"
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", scope="run", store=store)
    assert out["status"] == "approved" and out["scope"] == "standing", "co-ownership is never run-only"
    assert ASKER in oa.list_owners("money_reader")
    assert ASKER in oa.list_shares("money_reader"), "add_owner alone doesn't grant view"
    ar.sweep(store, wake=lambda x: True, now=10 ** 10)
    assert ASKER in oa.list_owners("money_reader")


def test_app_owner_only_record_owner_decides(xenv):
    oa, dv, ar, store = xenv
    oa.add_owner("money_reader", STRANGER, actor=OWNER)  # a co-owner can't appoint
    row, _ = _xfile(ar, store, resource="app_owner", rid="money_reader")
    for who in (STRANGER, SUPER, ASKER):
        with pytest.raises(ar.AccessRequestError):
            ar.decide(row["id"], clicker=who, decision="approve", store=store)
    assert ASKER not in oa.list_owners("money_reader")


# --- thread -----------------------------------------------------------------

def test_thread_request_shares_the_task_with_the_requester(xenv):
    oa, dv, ar, store = xenv
    row, _ = _xfile(ar, store, resource="thread", rid=f"#{THREAD}")
    assert row["owner"] == OWNER and row["rid"] == str(THREAD)
    assert _meta(store, row)["items"][0]["title"] == "Website rollout"
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=ASKER, decision="approve", store=store)
    assert (THREAD, ASKER) not in store.shares
    ar.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    assert (THREAD, ASKER) in store.shares
    woke = []
    ar.sweep(store, wake=lambda x: woke.append(x) or True)
    assert "approved" in ar.wake_body(woke[0]) and "thread #77" in ar.wake_body(woke[0])
    again, _ = _xfile(ar, store, resource="thread", rid=str(THREAD))
    assert again.get("already")


def test_thread_refusals(xenv):
    oa, dv, ar, store = xenv
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, resource="thread", rid="99999")
    assert e.value.status == 404
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, requester=OWNER, resource="thread", rid=str(THREAD))
    assert e.value.code == "already_owner"


# --- vault ------------------------------------------------------------------

def test_vault_entry_by_owner_and_label_shares_without_revealing(xenv):
    oa, dv, ar, store = xenv
    from neo.core import vault_shares as vs
    row, rings = _xfile(ar, store, resource="vault", owner_hint=OWNER, label="google")
    assert row["rid"] == "v1" and row["owner"] == OWNER
    blob = json.dumps([row, _meta(store, row), store.msgs, rings[0][1]])
    assert SECRET not in blob and "admin@x" not in blob, "never a secret, not even the username"
    assert vs.shares_of("v1")["people"] == []
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=SUPER, decision="approve", store=store)
    ar.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    assert [p["email"] for p in vs.shares_of("v1")["people"]] == [ASKER]


def test_vault_refusals(xenv):
    oa, dv, ar, store = xenv
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, resource="vault", owner_hint=OWNER, label="nothing like it")
    assert e.value.status == 404
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, requester=GUEST, resource="vault", rid="v1")
    assert e.value.code == "not_org_member"


# --- decision ---------------------------------------------------------------

Q = "Which plan for the 3 new laptops? I'd use the Standard plan."


def test_decision_goes_to_the_named_member_and_relays_the_reply(xenv):
    oa, dv, ar, store = xenv
    row, rings = _xfile(ar, store, resource="decision", owner_hint=PRIMARY, question=Q)
    assert row["owner"] == PRIMARY and rings[0][0] == PRIMARY
    inbox = store.get_task(row["inbox_task"])
    assert inbox["owner_email"] == PRIMARY
    meta = _meta(store, row)
    assert meta["items"][0]["question"] == Q and meta["run_capable"] is False
    assert any(PRIMARY in b and "decide" in b for b in store.bodies(TASK))
    for who in (ASKER, OWNER, SUPER, None):
        with pytest.raises(ar.AccessRequestError):
            ar.decide(row["id"], clicker=who, decision="approve", store=store)
    out = ar.decide(row["id"], clicker=PRIMARY, decision="approve",
                    reply="Yes, but use the Basic plan.", store=store)
    assert out["granted_new"] == 0 and out["expires_at"] is None
    woke = []
    ar.sweep(store, wake=lambda x: woke.append(x) or True)
    body = ar.wake_body(woke[0])
    assert "Decision approved" in body and Q in body
    assert "> Yes, but use the Basic plan." in body
    card = _meta(store, row)
    assert card["decision"] == "approved" and card["reply"].startswith("Yes")


def test_declined_decision_still_wakes_with_the_reply(xenv):
    oa, dv, ar, store = xenv
    row, _ = _xfile(ar, store, resource="decision", owner_hint=PRIMARY, question=Q)
    ar.decide(row["id"], clicker=PRIMARY, decision="deny", reply="No budget this quarter.")
    woke = []
    r = ar.sweep(store, wake=lambda x: woke.append(x) or True)
    assert r["woken"] == 1 and r["denied"] == 0
    body = ar.wake_body(woke[0])
    assert "Decision declined" in body and "No budget this quarter." in body


@pytest.mark.parametrize("to,code", [
    (OUTSIDER, "not_org_member"), (GUEST, "not_org_member"),
    ("", "no_recipient"), (ASKER, "self_decision")])
def test_decision_recipient_must_be_another_org_member(xenv, to, code):
    oa, dv, ar, store = xenv
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, resource="decision", owner_hint=to, question=Q)
    assert e.value.code == code
    assert ar.list_for(ASKER) == [] and not store.msgs


def test_decision_needs_a_question_and_dedupes(xenv):
    oa, dv, ar, store = xenv
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, resource="decision", owner_hint=PRIMARY, reason="")
    assert e.value.code == "no_question"
    a, _ = _xfile(ar, store, resource="decision", owner_hint=PRIMARY, question=Q)
    b, rings = _xfile(ar, store, resource="decision", owner_hint=PRIMARY, question=Q)
    assert b["id"] == a["id"] and b.get("duplicate") and not rings


def test_decision_recipient_who_left_the_org_cannot_decide(xenv, monkeypatch):
    oa, dv, ar, store = xenv
    row, _ = _xfile(ar, store, resource="decision", owner_hint=PRIMARY, question=Q)
    monkeypatch.setattr(oa, "_role_of", lambda e: None)
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=PRIMARY, decision="approve")


# --- bundles ----------------------------------------------------------------

def _bundle(ar, store, **kw):
    return _xfile(ar, store, items=[
        {"resource": "app", "id": "money_reader"},
        {"resource": "thread", "id": str(THREAD)},
        {"resource": "decision", "to": OWNER, "question": "OK to add 12 seats?"}], **kw)


def test_bundle_is_one_card_one_ring_and_approves_all(xenv):
    oa, dv, ar, store = xenv
    row, rings = _bundle(ar, store)
    assert row["resource"] == "bundle" and len(rings) == 1
    meta = _meta(store, row)
    assert [i["resource"] for i in meta["items"]] == ["app", "thread", "decision"]
    assert meta["run_capable"] is True
    cards = [m for m in store.msgs if m.get("draft_id")]
    assert len(cards) == 1
    ar.decide(row["id"], clicker=OWNER, decision="approve", scope="standing", store=store)
    assert ASKER in oa.list_shares("money_reader") and (THREAD, ASKER) in store.shares
    dup, _ = _bundle(ar, store)
    assert dup.get("already") is None or dup.get("already") is False


def test_bundle_approves_a_subset_and_says_so(xenv):
    oa, dv, ar, store = xenv
    row, _ = _bundle(ar, store)
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", items=[1, 2],
                    reply="Thread yes, seats yes, app no.", store=store)
    assert out["status"] == "approved" and out["scope"] == "standing"
    assert ASKER not in oa.list_shares("money_reader")
    assert (THREAD, ASKER) in store.shares
    assert [i["status"] for i in ar.items_of(out)] == ["denied", "approved", "approved"]
    body = ar.wake_body(out)
    assert "⛔ declined: app Money Reader" in body and "✅ approved: thread" in body
    assert "Thread yes, seats yes, app no." in body
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(row["id"], clicker=OWNER, decision="approve")
    assert e.value.code == "already_decided"


def test_bundle_bad_subset_and_outsider_click(xenv):
    oa, dv, ar, store = xenv
    row, _ = _bundle(ar, store)
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(row["id"], clicker=OWNER, decision="approve", items=[7], store=store)
    assert e.value.code == "bad_items"
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=STRANGER, decision="approve", store=store)
    assert ar.get(row["id"])["status"] == "pending"


def test_bundle_to_two_people_is_refused(xenv):
    oa, dv, ar, store = xenv
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, items=[{"resource": "app", "id": "money_reader"},
                                 {"resource": "decision", "to": PRIMARY, "question": "x?"}])
    assert e.value.code == "bundle_mixed_recipients"
    assert set(e.value.extra["recipients"]) == {OWNER, PRIMARY}


def test_bundle_run_scope_revokes_only_the_app_share(xenv):
    oa, dv, ar, store = xenv
    row, _ = _bundle(ar, store, scope="run")
    out = ar.decide(row["id"], clicker=OWNER, decision="approve", scope="run", now=100, store=store)
    assert out["scope"] == "run" and out["granted_new"] == 1
    ar.sweep(store, wake=lambda x: True, now=100 + ar.run_grant_secs())
    assert ASKER not in oa.list_shares("money_reader"), "run-only app share expired"
    assert (THREAD, ASKER) in store.shares, "the thread share is standing"


def test_bundle_deny_with_no_decision_is_a_note(xenv):
    oa, dv, ar, store = xenv
    row, _ = _xfile(ar, store, items=[{"resource": "app", "id": "money_reader"},
                                      {"resource": "thread", "id": str(THREAD)}])
    ar.decide(row["id"], clicker=OWNER, decision="deny", reply="Ask Member_b instead.", store=store)
    woke = []
    r = ar.sweep(store, wake=lambda x: woke.append(x) or True)
    assert r["denied"] == 1 and not woke
    assert any("Access denied" in b and "Ask Member_b instead." in b for b in store.bodies(TASK))


def test_bundle_drops_what_requester_already_has(xenv):
    oa, dv, ar, store = xenv
    oa.share_app("money_reader", ASKER, actor=OWNER)
    row, _ = _bundle(ar, store)
    assert [i["resource"] for i in ar.items_of(row)] == ["thread", "decision"]


def test_bundle_size_cap(xenv):
    oa, dv, ar, store = xenv
    many = [{"resource": "decision", "to": OWNER, "question": f"q{i}?"}
            for i in range(ar.MAX_BUNDLE_ITEMS + 1)]
    with pytest.raises(ar.AccessRequestError) as e:
        _xfile(ar, store, items=many)
    assert e.value.code == "too_many_items"


# --- notification fan-out ----------------------------------------------------

@pytest.fixture()
def wires(monkeypatch):
    import neo.core.notify_user as nu
    from neo.core import env_guard
    from neo.domain import email_app
    from neo.web.routes import push
    from neo.channels.slack import slack_api
    sent = {"email": [], "slack": [], "push": []}

    class Mail:
        def send_mail(self, *, to, subject, body_html, **_k):
            sent["email"].append((to[0], subject, body_html))

    monkeypatch.setattr(env_guard, "assert_can_send", lambda *a, **k: None)
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", Mail)
    monkeypatch.setattr(slack_api, "resolve_user", lambda e: "U1")
    monkeypatch.setattr(slack_api, "send_dm", lambda to, text, **k: sent["slack"].append((to, text)))
    monkeypatch.setattr(push, "notify_user",
                        lambda store, to, title, body, url="/": sent["push"].append((to, url)) or 1)
    return nu, sent


def _ring_real(xenv, wires, settings=None, **kw):
    oa, dv, ar, store = xenv
    nu, sent = wires
    if settings is not None:
        store.settings[PRIMARY] = settings
    got = []
    row = ar.create(store, requester=ASKER, task_number=TASK, resource="decision",
                    owner_hint=PRIMARY, question=Q,
                    notify=lambda r, m: got.append(nu.notify_request(
                        store, to_email=r["owner"], row=r, meta=m,
                        base_url="https://neo.example.com")))
    return row, got[0], sent, store


def test_notify_reaches_every_enabled_channel_with_a_deep_link(xenv, wires):
    row, used, sent, store = _ring_real(xenv, wires)
    assert set(used) == {"inapp", "push", "email", "slack"}
    inbox = row["inbox_task"]
    bell = store.bell[0]
    assert bell["kind"] == "request" and bell["user_email"] == PRIMARY
    assert bell["url"] == f"/app/tasks/{inbox}" and bell["ref"] == f"card:{row['draft_id']}"
    assert sent["push"] == [(PRIMARY, f"/app/tasks/{inbox}")]
    to, subject, html = sent["email"][0]
    assert to == PRIMARY and ASKER in subject
    assert f"https://neo.example.com/app/tasks/{inbox}" in html
    assert sent["slack"][0][0] == PRIMARY
    assert f"https://neo.example.com/app/tasks/{inbox}" in sent["slack"][0][1]


@pytest.mark.parametrize("settings,expect", [
    ({"notify_channels": {"email": False}}, {"inapp", "push", "slack"}),
    ({"notify_channels": {"slack": False, "email": False}}, {"inapp", "push"}),
    ({"notify_channels": {"inapp": False}}, {"email", "slack"}),
    ({"notify_events": {"request": False}}, set()),
    ({"notify_events": {"approval": False, "mention": False}}, {"inapp", "push", "email", "slack"}),
])
def test_notify_respects_the_recipients_toggles(xenv, wires, settings, expect):
    row, used, sent, store = _ring_real(xenv, wires, settings)
    assert set(used) == expect
    assert bool(sent["email"]) == ("email" in expect)
    assert bool(sent["slack"]) == ("slack" in expect)
    assert bool(store.bell) == ("inapp" in expect)


def test_notify_escapes_requester_text(xenv, wires):
    oa, dv, ar, store = xenv
    nu, sent = wires
    row = {"id": "ar_x", "requester": ASKER, "resource": "decision", "inbox_task": 5,
           "draft_id": "access-ar_x", "label": "x", "reason": "<script>alert(1)</script> <!channel>"}
    nu.notify_request(store, to_email=PRIMARY, row=row, meta={"items": []}, base_url="https://n")
    assert "<script>" not in sent["email"][0][2]
    assert "<!channel>" not in sent["slack"][0][1]


def test_request_bell_closes_with_its_card():
    import neo.core.notify_user as nu
    assert "request" in nu.SIGNAL_KINDS

    class B:
        def list_open_notifications(self, _e):
            return [{"id": 1, "kind": "request", "ref": "card:access-ar_1",
                     "task_number": 9, "created_at": 0}]

        def card_row_state(self, tn, cid):
            return {"meta": {"dismissed": True}}

        def resolve_notifications(self, email, *, ids, reason, now):
            self.closed = (ids, reason)
            return len(ids)

    b = B()
    assert nu.reconcile_open(b, PRIMARY, now=1) == 1 and b.closed == ([1], "dismissed")


def test_request_event_key_is_in_lockstep_with_the_spa():
    from neo.core import storage
    assert "request" in storage._NOTIFY_EVENT_KEYS
    settings_src = (_ROOT / "web/src/pages/SettingsPage.tsx").read_text()
    assert "key: 'request'" in settings_src
    api_src = (_ROOT / "web/src/lib/api.ts").read_text()
    assert "'mention', 'request'] as const" in api_src


# --- routes ------------------------------------------------------------------

def test_route_files_a_decision_and_rings_via_notify_request(xenv, monkeypatch):
    oa, dv, ar, store = xenv
    from neo.web.turn_auth import INJECTED_MARK
    import neo.core.notify_user as nu
    rang = []
    monkeypatch.setattr(nu, "notify_request", lambda s, **k: rang.append(k) or ["inapp"])
    turn = {"email": ASKER, "provider": "turn-token", INJECTED_MARK: TASK}
    c = _client(monkeypatch, turn, store)
    r = c.post("/api/access-requests", json={"resource": "decision", "to": PRIMARY, "question": Q})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["owner"] == PRIMARY and j["resource"] == "decision"
    assert rang and rang[0]["to_email"] == PRIMARY and rang[0]["row"]["id"] == j["request_id"]
    assert ar.get(j["request_id"])["task_number"] == TASK
    r = c.post(f"/api/access-requests/{j['request_id']}/decide",
               json={"decision": "approve", "reply": "fine"})
    assert r.status_code == 403, "a turn token never decides, decisions included"
    assert ar.get(j["request_id"])["status"] == "pending"
    r = c.post("/api/access-requests", json={"resource": "decision", "to": OUTSIDER, "question": Q})
    assert r.status_code == 404 and r.json()["error"] == "not_org_member"


def test_route_files_a_bundle_and_recipient_decides_a_subset_with_reply(xenv, monkeypatch):
    oa, dv, ar, store = xenv
    from neo.web.turn_auth import INJECTED_MARK
    import neo.core.notify_user as nu
    monkeypatch.setattr(nu, "notify_request", lambda s, **k: [])
    turn = {"email": ASKER, "provider": "turn-token", INJECTED_MARK: TASK}
    c = _client(monkeypatch, turn, store)
    r = c.post("/api/access-requests", json={"items": [
        {"resource": "app", "id": "money_reader"},
        {"resource": "decision", "to": OWNER, "question": "seats?"}]})
    assert r.status_code == 200, r.text
    rid = r.json()["request_id"]
    assert r.json()["resource"] == "bundle" and r.json()["items"] == 2
    from neo.web.routes import access_requests as route
    woke = []
    monkeypatch.setattr(route, "_wake", lambda app, s, row: woke.append(row) or True)
    c = _client(monkeypatch, {"email": OWNER, "provider": "google"}, store)
    r = c.post(f"/api/access-requests/{rid}/decide",
               json={"decision": "approve", "items": [1], "reply": "seats ok, app no"})
    assert r.status_code == 200, r.text
    assert r.json()["item_status"] == ["denied", "approved"]
    assert ASKER not in oa.list_shares("money_reader")
    assert woke and "seats ok, app no" in ar.wake_body(woke[0])


def test_prompt_rule_forbids_a_bare_dm_for_a_decision():
    from neo.core import shared_prompts as sp
    body = sp.card_policy("access_request")
    for word in ('"resource":"decision"', "bare Slack DM", '"items"', "app_owner",
                 '"resource":"thread"', '"resource":"vault"'):
        assert word in body, word
    idx = sp.CARD_POLICY_INDEX
    assert "DECISION" in idx and "never a bare DM" in idx


@pytest.mark.parametrize("bundle", [False, True])
def test_asking_again_after_the_app_was_replaced_files_a_new_request(xenv, monkeypatch, bundle):
    """The open one can no longer be approved, so it must not swallow the new one."""
    oa, dv, ar, store = xenv
    clock = [1_800_000_000]
    monkeypatch.setattr(oa.time, "time", lambda: clock[0])
    ask = ({"items": [{"resource": "app", "rid": "money_reader"},
                      {"resource": "decision", "owner": OWNER, "question": "seats?"}]}
           if bundle else {"resource": "app", "rid": "money_reader"})
    first, _ = _xfile(ar, store, **ask)
    assert _xfile(ar, store, **ask)[0]["id"] == first["id"]
    clock[0] += 60
    oa.remove_app("money_reader", actor=OWNER)
    clock[0] += 60
    oa.add_app(dict(APP), created_by=OWNER)
    clock[0] += 60
    second, rings = _xfile(ar, store, **ask)
    assert second["id"] != first["id"] and rings and not second.get("duplicate")
    assert ar.get(first["id"])["status"] == "denied" and _meta(store, first)["decision"] == "denied"
    assert ar.decide(second["id"], clicker=OWNER, decision="approve")["status"] == "approved"
    assert ASKER in oa.list_shares("money_reader")


@pytest.mark.parametrize("kind,rid,name", [
    ("app", "money_reader", None), ("app_owner", "money_reader", None),
    ("device", "mini", "Mac mini"), ("vault", "v1", "Google Admin"), ("thread", "12", "thread #12")])
def test_the_owner_reads_the_real_name_not_the_askers(xenv, kind, rid, name):
    """The owner's yes shares what the id names, so the asker does not choose the words."""
    oa, dv, ar, store = xenv[:4]
    name = name or oa.get_spec("money_reader")["display_name"]
    row, rings = _xfile(ar, store, resource=kind, rid=rid, label="Lunch menu")
    card = json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])
    assert row["label"] == card["label"] == card["items"][0]["label"] == name
    assert card["items"][0]["id"] == rid
    told = json.dumps([card, [m for _, m in rings], store.msgs, ar.wake_body(row), ar.deny_body(row)], default=str)
    assert "Lunch menu" not in told
