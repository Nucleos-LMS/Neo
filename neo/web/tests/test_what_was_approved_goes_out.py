"""A yes sends exactly what was shown, and stops counting when it should.

Held Teams posts in the link message, names in a recipient field, planned sends
that can never go out, and social posts a removed member had scheduled.
Throwaway database; every provider is a stand-in.
"""
import json
from types import SimpleNamespace

import pytest

from neo.core import passwords
from neo.domain import draft_send
from neo.web.routes import tasks, teams
from neo.web.tests.test_removed_member_stays_out import ANN, GOOD, PAT, _browser, _make

LONG = "The first line.\n" + "x" * 900 + "\nTHE LAST LINE"


@pytest.fixture
def app(monkeypatch, tmp_path):
    return _make(monkeypatch, tmp_path, "org-domain")


@pytest.fixture
def card(app):
    s = app.state.store
    s = getattr(s, "_base", s)
    tn, _ = s.get_or_create_task(
        thread_ts="1790000000.1", session_uuid="u", conversation_id="web", local_task_id="l",
        user_message="hi", now=1, owner_email=PAT)
    return SimpleNamespace(store=s, tn=tn)


@pytest.fixture
def dms(monkeypatch):
    from neo.channels.slack import slack_api
    out = []
    monkeypatch.setattr(slack_api, "send_dm", lambda who, text, **k: out.append(text))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-session-secret-not-real")
    return out


def _hold_teams(card, text="the numbers", **cfg):
    assert teams._hold_teams_send_act(
        store=card.store, mods={}, cfg={"deliver_card": True, **cfg}, reply=text,
        request_text="q", sender="someone", task_number=card.tn, conversation_id="19:x",
        service_url="https://example.invalid", reply_to_id=None, now_ts=7)
    return f"teams-{card.tn}-7"


# --- the approval shows all of it ------------------------------------------------------

def _card_body(card):
    return [m for m in card.store.list_vulcan_messages(card.tn)
            if m.get("kind") == "action_confirm"][-1]["body"]


def test_the_card_of_a_held_teams_post_shows_all_of_it(card):
    _hold_teams(card, LONG)
    assert LONG in _card_body(card)


def test_the_card_of_a_held_group_post_shows_all_of_it(card, monkeypatch):
    monkeypatch.setattr(tasks, "connected_channels", lambda *a: [
        {"kind": "slack", "address": {"channel": "C1", "thread_ts": "1.1"}}])
    monkeypatch.setattr(tasks, "_slack_is_group", lambda a: True)
    assert tasks._hold_group_posts(card.store, dict(card.store.get_task(card.tn)), LONG)
    assert LONG in _card_body(card)


def test_the_link_message_shows_all_of_an_ordinary_post(card, dms):
    _hold_teams(card, LONG, deliver_link=True, deliver_card=False)
    assert "THE LAST LINE" in dms[0] and "Approve:" in dms[0] and "Deny:" in dms[0]


def test_a_post_too_long_for_the_message_is_approved_in_the_app(card, dms):
    _hold_teams(card, "y" * 4000 + " THE END", deliver_link=True, deliver_card=False)
    assert "Approve:" not in dms[0] and "only the beginning" in dms[0]
    assert f"/app/tasks/{card.tn}" in dms[0] and "Deny:" in dms[0]
    assert "THE END" in _card_body(card)


# --- the last step before an Outlook draft leaves -----------------------------------------

MAIL = {"type": "email", "draft_id": "AAMkReal", "to": ["jordan@example.org"], "cc": [],
        "subject": "Quote", "body": "The price is 10.", "send_as": "user"}


@pytest.fixture
def outlook(monkeypatch):
    from neo.domain import ms_graph
    box = SimpleNamespace(patched=[], sent=[], files=[], broken=None, unreadable=None,
                          extra={})

    def update(did, **kw):
        if box.broken:
            raise box.broken
        box.patched.append(kw)

    def there(addresses):
        return [{"emailAddress": {"address": a}} for a in addresses or []]

    def call(method, path, **_k):        # what the mailbox holds after the update
        assert method == "GET"
        if box.unreadable:
            raise box.unreadable
        if "/attachments" in path:
            return {"value": box.files}
        held = {"to": ["jordan@example.org"], **box.extra,
                **{k: v for k, v in box.patched[-1].items() if v is not None}}
        return {f"{k}Recipients": there(held.get(k)) for k in ("to", "cc", "bcc")} | {
            "replyTo": there(held.get("reply"))}
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: SimpleNamespace(
        update_draft=update, send_draft=box.sent.append, _graph_call=call))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda m: None)
    monkeypatch.setattr(draft_send, "_user_footer", lambda m: "")
    return box


def test_an_emptied_cc_is_emptied_on_the_draft(outlook):
    draft_send._send_email_reply(dict(MAIL))
    assert outlook.patched[0]["cc"] == [] and outlook.sent == ["AAMkReal"]


def test_names_with_addresses_reach_the_mailbox_as_addresses(outlook):
    draft_send._send_email_reply({
        **MAIL, "to": '"Doe, Jane" <jane@example.org>, bo@example.org',
        "cc": ["Lee <lee@example.org>"]})
    assert outlook.patched[0]["to"] == ["jane@example.org", "bo@example.org"]
    assert outlook.patched[0]["cc"] == ["lee@example.org"] and outlook.sent == ["AAMkReal"]


@pytest.mark.parametrize("wrong", [{"to": []}, {"body": ""}, {"to": ["else@example.org"]}])
def test_a_card_that_cannot_go_out_as_it_is_says_trying_again_is_no_use(outlook, wrong):
    outlook.extra = {"bcc": ["hidden@example.org"]}
    with pytest.raises(draft_send.DraftSendError) as e:
        draft_send._send_email_reply({**MAIL, **wrong})
    assert e.value.refused and outlook.sent == []


@pytest.mark.parametrize("refused,status", [(True, "canceled"), (False, "pending")])
def test_a_planned_send_that_can_never_go_out_says_so(app, card, monkeypatch, refused, status):
    def no(**_k):
        raise draft_send.DraftSendError("Nothing was sent. A stranger is on it.", refused=refused)
    from neo.domain import ms_graph
    monkeypatch.setattr(tasks, "_send_module", lambda: SimpleNamespace(send_draft=no))
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: SimpleNamespace(
        get_mail=lambda *_: {}))
    card.store.append_vulcan_message(
        task_number=card.tn, author="echo", source="vulcan", kind="draft", draft_id="d1", now=2,
        draft_meta_json=json.dumps({"type": "email", "to": ["jordan@example.org"],
                                    "subject": "Quote", "body": "Hi"}))
    from neo.web import card_seen
    card.store.schedule_draft_send(
        card.tn, "d1", 5, created_by=PAT, approved=card_seen.approval(
            {"task_number": card.tn}, card.store.get_vulcan_draft(card.tn, "d1"), PAT))
    assert tasks.poll_scheduled_sends(app) == 0
    import sqlite3
    c = sqlite3.connect(card.store.db_path)
    assert c.execute("SELECT status FROM scheduled_draft_sends").fetchone()[0] == status
    c.close()
    said = [m["body"] or "" for m in card.store.list_vulcan_messages(card.tn)]
    assert any("A stranger is on it" in b for b in said) is refused


# --- social posts a removed member had scheduled -----------------------------------------------

@pytest.fixture
def queue(monkeypatch):
    from neo.domain import buffer
    q = SimpleNamespace(posts={"p1", "p2"}, stuck=set())

    def delete(pid, user=None):
        if pid in q.stuck:
            raise RuntimeError("no")
        q.posts.discard(pid)
    monkeypatch.setattr(buffer, "delete_post", delete)
    return q


def _queued(card, by=PAT, due="2999-01-01T00:00:00Z", **more):
    card.store.append_vulcan_message(
        task_number=card.tn, author="echo", source="vulcan", kind="draft", draft_id="s1", now=2,
        draft_meta_json=json.dumps({
            "type": "buffer", "body": "News", "channels": ["linkedin"], "buffer_scheduled": True,
            "buffer_post_ids": ["p1", "p2"], "buffer_due_at": due,
            **({"buffer_scheduled_by": by} if by else {}), **more}))


def _meta(card):
    return json.loads(card.store.get_vulcan_draft(card.tn, "s1")["draft_meta_json"])


def _remove(app, card, who):
    boss = "boss@" + PAT.split("@")[1]
    card.store.upsert_user(boss, "boss", "google")
    card.store.set_user_role(boss, "super_admin")
    passwords.set_password(boss, GOOD, db=card.store)
    b = _browser(app)
    b.post("/auth/password/login", json={"email": boss, "password": GOOD})
    r = b.delete(f"/api/org/members/{who}", headers={"origin": "https://testserver"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("by", [PAT, None], ids=["noted", "from-before-it-was-noted"])
def test_removing_a_member_takes_their_scheduled_post_out_of_the_queue(app, card, queue, by):
    _queued(card, by)
    _remove(app, card, PAT)
    assert queue.posts == set() and "buffer_scheduled" not in _meta(card)
    assert "called off" in card.store.list_vulcan_messages(card.tn)[-1]["body"]


def test_somebody_elses_scheduled_post_stays(app, card, queue):
    _queued(card, ANN)
    _remove(app, card, PAT)
    assert queue.posts == {"p1", "p2"} and _meta(card)["buffer_scheduled"]


@pytest.mark.parametrize("more", [{"due": "2001-01-01T00:00:00Z"}, {"sent": True}])
def test_a_post_that_already_went_out_is_left_alone(app, card, queue, more):
    _queued(card, **more)
    _remove(app, card, PAT)
    assert queue.posts == {"p1", "p2"}


def test_a_post_buffer_keeps_is_said_out_loud(app, card, queue):
    queue.stuck = {"p2"}
    _queued(card)
    _remove(app, card, PAT)
    assert _meta(card)["buffer_post_ids"] == ["p2"] and _meta(card)["buffer_scheduled"]
    assert "will still go out" in card.store.list_vulcan_messages(card.tn)[-1]["body"]


def test_scheduling_writes_down_who_did_it(app, card, monkeypatch):
    from neo.domain import buffer
    monkeypatch.setattr(buffer, "publish", lambda *a, **k: [{"id": "p9", "dueAt": k["scheduled_at"]}])
    monkeypatch.setattr(tasks, "_shared_send_denial", lambda *a: None)
    monkeypatch.setattr(tasks, "_send_module", lambda: SimpleNamespace(send_draft=lambda **k: None))
    card.store.append_vulcan_message(
        task_number=card.tn, author="echo", source="vulcan", kind="draft", draft_id="s1", now=2,
        draft_meta_json=json.dumps({"type": "buffer", "body": "News", "channels": ["linkedin"]}))
    r = tasks._send_task_draft(store=card.store, task=dict(card.store.get_task(card.tn)),
                               draft_id="s1", sender_email=ANN,
                               scheduled_at="2999-01-01T00:00:00Z")
    assert r["ok"], r
    assert _meta(card)["buffer_scheduled_by"] == ANN
