"""Multi-user phase 1: two people in one thread, each sees and
acts only as THEMSELVES.

What this pins, server-side, in a shared task (owner Owner, member Member):

  * Member's "Connect Acme Portal" / "Connect Gmail" cards must not
    render in Owner's thread or ring Owner's bell + push. A card is for the person
    whose turn produced it: stored with that AUDIENCE, returned by the
    message APIs only to them, and its notifications go only to them.
  * Thread access alone does not let a member tap a card. A tap on another
    person's card is a 403.
  * "connection restored" must not resume EVERY task with a matching connect
    card as the task owner. It resumes only the connecting person's card, as them.
  * The requester rides the composer -> session-worker submit, so the worker
    never has to guess who is asking from "newest human author".

Hermetic: throwaway state DB, fake OAuth, delivery's outbound half stubbed.
Paths are relative to this file (the promotion gate runs a detached
worktree).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

OWNER = "owner@example.com"   # thread owner
MEMBER = "member@example.com"   # member the thread is shared with

_PORTAL = SimpleNamespace(
    slug="acme_portal", display_name="Acme Portal",
    kind="browser_session", start_route="/browser-session/acme_portal",
    token_file=None, oauth_client_file=None,
)

MEMBER_REPLY = (
    "Here is the sign-in for your Acme Portal.\n\n"
    '[CONNECT_CARD: {"slug": "acme_portal", "mode": "connect", '
    '"reason": "read your orders"}]\n'
)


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
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "mu-phase1.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _client_as(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def _base(app):
    s = app.state.store
    return s._base if hasattr(s, "_base") else s


@pytest.fixture
def shared_task(app):
    base = _base(app)
    n, _ = base.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="FSA receipts", now=int(time.time()),
        task_kind="dm_claude", owner_email=OWNER,
    )
    assert base.share_task(n, MEMBER, shared_by=OWNER)
    return n


@pytest.fixture
def quiet(monkeypatch):
    """Stub delivery's outbound half; capture push + bell recipients."""
    from neo.web.routes import tasks as tasks_mod
    from neo.core import integrations_registry as reg_mod
    from neo.web.routes import push as push_mod
    from neo.core import notify_user as bell_mod

    sent = {"push": [], "bell": []}
    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    monkeypatch.setattr(reg_mod, "get_integration",
                        lambda slug: _PORTAL if slug == "acme_portal" else None)
    monkeypatch.setattr(push_mod, "notify_user",
                        lambda store, to, *a, **kw: sent["push"].append(to))
    monkeypatch.setattr(bell_mod, "notify_approval",
                        lambda store, *, to_email, **kw: sent["bell"].append(to_email))
    monkeypatch.setattr(bell_mod, "notify_blocked",
                        lambda store, *, to_email, **kw: sent["bell"].append(to_email))
    return SimpleNamespace(tasks=tasks_mod, sent=sent)


def _deliver_as(quiet, app, task_number, requester, text=MEMBER_REPLY):
    base = _base(app)
    task = base.get_task(task_number)
    ok = quiet.tasks._deliver_neo_reply(base, dict(task), text,
                                        requester=requester)
    assert ok is True


def _messages(client, n):
    r = client.get(f"/api/tasks/{n}/messages?since=0", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def _kinds(msgs):
    return [m.get("kind") for m in msgs]


# --- 1. a card belongs to the person whose turn made it --------------------


def test_card_is_stored_with_the_requester_as_audience(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER)
    rows = [m for m in _base(app).list_vulcan_messages(shared_task)
            if m.get("kind") == "connect"]
    assert len(rows) == 1
    assert rows[0].get("audience") == MEMBER
    assert rows[0].get("principal") == MEMBER


def test_owner_never_receives_members_private_card(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER)
    owner = _client_as(app, OWNER)
    msgs = _messages(owner, shared_task)
    assert "connect" not in _kinds(msgs), "Member's connect card leaked to Owner"
    # ...but the shared conversation (the prose reply) is still his to read.
    assert any("Acme Portal" in (m.get("body") or "") for m in msgs)


def test_member_receives_her_own_card(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER)
    member = _client_as(app, MEMBER)
    assert "connect" in _kinds(_messages(member, shared_task))


def test_and_vice_versa_members_never_see_owners_card(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, OWNER)
    member = _client_as(app, MEMBER)
    assert "connect" not in _kinds(_messages(member, shared_task))
    owner = _client_as(app, OWNER)
    assert "connect" in _kinds(_messages(owner, shared_task))


def test_task_detail_open_also_filters(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER)
    owner = _client_as(app, OWNER)
    r = owner.get(f"/api/tasks/{shared_task}?tail=60", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    every = list(body.get("messages") or []) + list(body.get("pending_cards") or [])
    assert "connect" not in _kinds(every)


# --- 2. notifications fan out to the requester, not the owner --------------


def test_members_card_rings_only_the_member(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER)
    assert quiet.sent["bell"], "the connect card must ring someone's bell"
    assert set(quiet.sent["bell"]) == {MEMBER}, quiet.sent["bell"]
    assert set(quiet.sent["push"]) == {MEMBER}, quiet.sent["push"]


def test_owners_turn_still_rings_the_owner(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, OWNER)
    assert set(quiet.sent["bell"]) == {OWNER}
    assert set(quiet.sent["push"]) == {OWNER}


def test_blocked_ring_goes_to_the_requester(app, shared_task, quiet):
    _deliver_as(quiet, app, shared_task, MEMBER,
                text="I need your pick.\n[BLOCKED: choose a region]\n")
    assert set(quiet.sent["bell"]) == {MEMBER}, quiet.sent["bell"]


# --- 3. a tap on another person's card is refused server-side --------------


def _member_draft(app, n, draft_id="email-member-1"):
    meta = {"type": "email", "to": ["supplier@example.org"], "subject": "Letter",
            "body": "hi", "draft_id": draft_id}
    _base(app).append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        body="", draft_id=draft_id, draft_meta_json=json.dumps(meta),
        principal=MEMBER, audience=MEMBER, now=int(time.time()),
    )
    return draft_id


@pytest.mark.parametrize("verb,path", [
    ("post", "/send"),
    ("post", "/schedule"),
    ("patch", ""),
    ("delete", ""),
])
def test_owner_cannot_act_on_members_draft(app, shared_task, verb, path):
    d = _member_draft(app, shared_task)
    owner = _client_as(app, OWNER)
    r = getattr(owner, verb)(f"/api/tasks/{shared_task}/drafts/{d}{path}",
                            **({"json": {"send_at": int(time.time()) + 3600}}
                               if verb != "delete" else {}))
    assert r.status_code == 403, (r.status_code, r.text)
    assert r.json().get("error") == "not_card_audience"


def test_member_can_act_on_her_own_draft(app, shared_task):
    d = _member_draft(app, shared_task)
    member = _client_as(app, MEMBER)
    r = member.patch(f"/api/tasks/{shared_task}/drafts/{d}", json={"subject": "Letter v2"})
    assert r.status_code != 403, r.text


def test_owner_cannot_confirm_members_action_card(app, shared_task):
    _base(app).append_vulcan_message(
        task_number=shared_task, author="echo", source="vulcan",
        kind="action_confirm", body="Share?", action_id="act-member-1",
        draft_meta_json=json.dumps({"tool": "noop"}),
        principal=MEMBER, audience=MEMBER, now=int(time.time()),
    )
    owner = _client_as(app, OWNER)
    for verb in ("confirm", "dismiss"):
        r = owner.post(f"/api/tasks/{shared_task}/actions/act-member-1/{verb}")
        assert r.status_code == 403, (verb, r.status_code, r.text)


# --- 4. a restored connection resumes only the connecting person ------------


def test_connection_restored_resumes_only_the_connecting_person(app, quiet, monkeypatch):
    base = _base(app)

    def _task(owner):
        n, _ = base.get_or_create_task(
            thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
            local_task_id=None, user_message="x", now=int(time.time()),
            task_kind="dm_claude", owner_email=owner,
        )
        return n

    shared = _task(OWNER)
    base.share_task(shared, MEMBER, shared_by=OWNER)
    owners_own = _task(OWNER)
    # Member's card in the shared thread; Owner's card for the same app elsewhere.
    for n, who in ((shared, MEMBER), (owners_own, OWNER)):
        base.append_vulcan_message(
            task_number=n, author="echo", source="vulcan", kind="connect",
            body="", draft_id="connect-google_personal",
            draft_meta_json=json.dumps({"slug": "google_personal"}),
            principal=who, audience=who, now=int(time.time()),
        )
    resumed = []
    monkeypatch.setattr(quiet.tasks, "_run_composer_message",
                        lambda **kw: resumed.append(
                            (kw["task"]["task_number"], kw.get("principal"))))
    quiet.tasks.notify_connection_restored(
        app, slug="google_personal", display_name="Google", user_email=MEMBER)
    assert resumed == [(shared, MEMBER)], resumed


# --- 5. the requester rides the submit to the session worker ----------------


def test_composer_submit_names_the_requester(app, shared_task, monkeypatch):
    from neo.web import neo_session_client as nsc
    from neo.web.routes import tasks as tasks_mod

    seen = {}

    def _submit(tn, body, **kw):
        seen.update(kw, tn=tn)
        return True

    monkeypatch.setattr(nsc, "submit", _submit)
    monkeypatch.setattr(nsc, "available", lambda *a, **k: True)
    monkeypatch.setattr(tasks_mod, "_ensure_workspace_owned",
                        lambda *a, **k: None, raising=False)
    base = _base(app)
    task = base.get_task(shared_task)
    tasks_mod._run_composer_message(app=app, store=base, task=dict(task),
                                    body="please draft the letter to my supplier",
                                    author=MEMBER)
    deadline = time.time() + 10
    while "tn" not in seen and time.time() < deadline:
        time.sleep(0.05)
    assert seen.get("tn") == shared_task, "composer never reached the worker"
    assert seen.get("requester") == MEMBER, seen
    # and her message row carries her as its principal
    mine = [m for m in base.list_vulcan_messages(shared_task)
            if m.get("author") == MEMBER]
    assert mine and mine[-1].get("principal") == MEMBER
