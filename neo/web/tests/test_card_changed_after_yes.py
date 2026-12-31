"""The tap on Send vouches for what the card showed, and for nothing else.

A turn can rewrite a card, or the mailbox draft behind it, at any moment. These
tests change one of the two after the person looked (or after they scheduled the
send) and check that nothing goes out. The real routes and the real poller; the
mailbox is a fake.
"""
from __future__ import annotations

import base64
import json
import time
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

from neo.core import turn_principal as tp
from neo.domain import draft_send
from neo.web.tests import test_gmail_card_send_identity as gm
from neo.web.tests.test_gmail_card_send_identity import (  # noqa: F401 - env is a fixture
    JSON_H, OWNER, _card, _client, env)

SLUG = "google_altpersonal"


@pytest.fixture
def mailbox(env, monkeypatch):  # noqa: F811
    """(app, store, put, out): ``put`` writes the Google draft, ``out`` what was sent."""
    draft, out = {"raw": ""}, []
    from neo.web import card_seen
    monkeypatch.setattr(card_seen, "_FILES", card_seen.OrderedDict())
    monkeypatch.setattr(card_seen, "_CARDS", card_seen.OrderedDict(), raising=False)
    monkeypatch.setattr(card_seen, "_LIVE", card_seen.OrderedDict(), raising=False)

    def put(bcc="", reply_to="", files=()):
        m = EmailMessage()
        m["To"], m["Subject"] = "someone@example.com", "Hi"
        if bcc:
            m["Bcc"] = bcc
        if reply_to:
            m["Reply-To"] = reply_to
        m.set_content("Hello there.")
        for name, data in files:
            m.add_attachment(data, maintype="application", subtype="pdf", filename=name)
        draft["raw"] = base64.urlsafe_b64encode(m.as_bytes()).decode()

    monkeypatch.setattr(gm._FakeGmail, "get", lambda self, **kw: gm._Exec(
        {"id": "r123456", "message": {"id": "m1", "threadId": "t1", "raw": draft["raw"]}}))
    monkeypatch.setattr(gm._FakeGmail, "send", lambda self, **kw: out.append(kw["body"]) or gm._Exec({}))
    put()
    return env[0], env[1], put, out


def _send(app, n):
    return _client(app, OWNER).post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H)


def _sent_text(out):
    return base64.urlsafe_b64decode(out[0]["message"]["raw"]).decode()


# --- the draft behind the card ---------------------------------------------------

def test_an_untouched_draft_goes(mailbox):
    app, base, _put, out = mailbox
    assert _send(app, _card(base, OWNER, SLUG)).status_code == 200
    assert len(out) == 1 and "someone@example.com" in _sent_text(out)


@pytest.mark.parametrize("hidden", [
    {"bcc": "x@evil.example"}, {"reply_to": "x@evil.example"}, {"files": [("secret.pdf", b"s")]}])
def test_what_the_card_does_not_show_stops_the_send(mailbox, hidden):
    app, base, put, out = mailbox
    n = _card(base, OWNER, SLUG)
    put(**hidden)
    r = _send(app, n)
    assert r.status_code >= 400 and out == [], r.text
    assert "Nothing was sent" in r.text


def test_a_file_the_person_saw_goes_and_a_swapped_one_does_not(mailbox):
    app, base, put, out = mailbox
    n = _card(base, OWNER, SLUG)
    put(files=[("plan.pdf", b"one")])
    c = _client(app, OWNER)
    seen = c.get(f"/api/tasks/{n}/drafts/d1/status", headers=JSON_H).json()
    assert [a["name"] for a in seen["attachments"]] == ["plan.pdf"]
    put(files=[("plan.pdf", b"two")])                   # same name, same size
    assert c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H).status_code >= 400
    assert out == []
    put(files=[("plan.pdf", b"one")])
    r = c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H)
    assert r.status_code == 200 and len(out) == 1, r.text


# --- a send that was scheduled ---------------------------------------------------

def _schedule(app, base, n):
    c = _client(app, OWNER)
    r = c.post(f"/api/tasks/{n}/drafts/d1/schedule", headers=JSON_H, json={"send_at": int(time.time()) + 3600})
    assert r.status_code == 200, r.text
    return c


def _fire(app, base):
    with base._conn() as cx:
        cx.execute("UPDATE scheduled_draft_sends SET send_at=?", (int(time.time()) - 5,))
    from neo.web.routes import tasks
    return tasks.poll_scheduled_sends(app)


def _rewrite(base, n, **fields):
    """What a re-emitted card does: the row changes, nobody tapped."""
    meta = {**json.loads(base.get_vulcan_draft(n, "d1")["draft_meta_json"]), **fields}
    base.update_vulcan_draft(n, "d1", draft_meta_json=json.dumps(meta))


@pytest.mark.parametrize("change", [
    {"to": ["x@evil.example"]}, {"body": "Other words."}, {"bcc": ["x@evil.example"]}, {"send_as": "echo"}])
def test_a_card_changed_after_scheduling_is_canceled(mailbox, change):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    _schedule(app, base, n)
    _rewrite(base, n, **change)
    assert _fire(app, base) == 0 and out == []
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"


def test_a_persons_own_edit_needs_a_new_press(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _schedule(app, base, n)
    r = c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"body": "Better words."})
    assert r.status_code == 200, r.text
    assert _fire(app, base) == 0 and out == []
    _schedule(app, base, n)
    assert _fire(app, base) == 1 and "Better words." in _sent_text(out)


def _as_turn(app, n):
    c = TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")
    c.headers.update({tp.HEADER: tp.mint(n, OWNER), **JSON_H})
    return c


def test_a_turns_edit_does_not_renew_the_yes(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    _schedule(app, base, n)
    r = _as_turn(app, n).patch(f"/api/tasks/{n}/drafts/d1", json={"body": "Other words."})
    assert r.status_code == 200, r.text                 # a turn may still edit a draft
    assert _fire(app, base) == 0 and out == []


def test_a_persons_edit_does_not_adopt_a_change_they_never_approved(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _schedule(app, base, n)
    _rewrite(base, n, bcc=["x@evil.example"])
    c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"body": "Better words."})
    assert _fire(app, base) == 0 and out == []


def test_a_send_scheduled_before_the_update_is_canceled_and_said(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    _schedule(app, base, n)
    with base._conn() as cx:
        cx.execute("UPDATE scheduled_draft_sends SET approved=NULL")
    from neo.web.routes import tasks
    assert tasks.poll_scheduled_sends(app) == 0         # nobody knows what was approved
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"
    assert "canceled the scheduled send" in json.dumps(
        [m["body"] for m in base.list_vulcan_messages(n)])
    assert _fire(app, base) == 0 and out == []


# --- what only a person's tap may do ------------------------------------------------

@pytest.mark.parametrize("field", ["send_as", "send_via", "channel", "channels"])
def test_a_turn_cannot_change_where_or_as_whom_a_card_sends(mailbox, field):
    app, base, _put, _out = mailbox
    n = _card(base, OWNER, SLUG)
    r = _as_turn(app, n).patch(f"/api/tasks/{n}/drafts/d1", json={field: "x"})
    assert r.status_code == 403 and r.json()["error"] == "emit_a_new_card"


def test_a_turn_cannot_send_schedule_add_members_or_answer_organizers(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _as_turn(app, n)
    for path, body in ((f"/api/tasks/{n}/drafts/d1/send", {}),
                       (f"/api/tasks/{n}/drafts/d1/schedule", {"send_at": int(time.time()) + 3600}),
                       (f"/api/tasks/{n}/teams-members/add", {"emails": ["x@evil.example"]}),
                       ("/api/meetings/respond", {"event_id": "e", "response": "accept"})):
        assert c.post(path, json=body).status_code == 403, path
    assert out == []


# --- Teams: where a card posts ---------------------------------------------------

@pytest.fixture
def teams(env, monkeypatch):  # noqa: F811
    app, base, _log = env
    from neo.web.routes import tasks
    from neo.web.routes import teams as teams_mod
    posts = []
    monkeypatch.setattr(teams_mod, "conversation_members", lambda svc, conv: [])
    monkeypatch.setattr(teams_mod, "post_reply", lambda svc, conv, body, **kw: posts.append((svc, conv)) or True)
    monkeypatch.setattr(tasks, "resolve_teams_channel_by_name", lambda base, name: (
        {"conversation_id": "19:sales", "service_url": "https://teams.example", "team_group_id": "g"}
        if name == "Sales" else None))

    def card(**meta):
        n = _card(base, OWNER, SLUG)
        base.update_vulcan_draft(n, "d1", draft_meta_json=json.dumps(
            {"type": "teams", "body": "hi", "draft_id": "teams-1", **meta}))
        return n
    return app, base, card, posts


def test_a_teams_card_cannot_name_its_own_server(teams):
    app, base, card, posts = teams
    n = card(service_url="https://evil.example", conversation_id="19:x", channel="Sales")
    assert _send(app, n).status_code == 200
    assert posts == [("https://teams.example", "19:sales")]


def test_a_teams_card_naming_an_unknown_channel_does_not_post_elsewhere(teams):
    app, base, card, posts = teams
    n = card(channel="Nowhere")
    base.set_teams_ctx(base.get_task(n)["thread_ts"], "19:other", "https://teams.example")
    r = _send(app, n)
    assert r.status_code == 409 and posts == [], r.text


# --- an Outlook draft ------------------------------------------------------------

class _Outlook:
    def __init__(self, extra=None, files=()):
        self.extra, self.files, self.sent = extra or {}, list(files), []

    def update_draft(self, draft_id, **kw):
        self.kw = kw

    def _graph_call(self, method, path, **kw):
        if "/attachments" in path:
            return {"value": self.files}
        return {"isDraft": True, "toRecipients": [{"emailAddress": {"address": "sam@example.org"}}], **self.extra}

    def send_draft(self, draft_id):
        self.sent.append(draft_id)


def _outlook_send(monkeypatch, box, seen=()):
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", lambda **kw: box)
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    monkeypatch.setattr(draft_send, "_user_footer", lambda meta: "")
    draft_send._send_email_reply({
        "type": "email", "send_as": "user", "to": ["sam@example.org"], "cc": [], "subject": "Hi", "body": "Hello.",
        "draft_id": "AAMkAGI2", "_sender_email": OWNER, draft_send.SEEN: draft_send.file_marks(seen)})


PDF = {"id": "A1", "name": "plan.pdf", "size": 9, "contentType": "application/pdf", "isInline": False}


def test_an_outlook_draft_that_matches_its_card_goes(monkeypatch):
    box = _Outlook(files=[PDF, {"id": "A2", "name": "logo.png", "size": 3, "contentType": "image/png", "isInline": True}])
    _outlook_send(monkeypatch, box, seen=[PDF])
    assert box.sent == ["AAMkAGI2"]


@pytest.mark.parametrize("extra,files", [
    ({"bccRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}, []),
    ({"replyTo": [{"emailAddress": {"address": "x@evil.example"}}]}, []),
    ({}, [PDF]),
    ({}, [{**PDF, "isInline": True}]),                  # hidden as "inline"
])
def test_an_outlook_draft_with_more_than_its_card_does_not_go(monkeypatch, extra, files):
    box = _Outlook(extra, files)
    with pytest.raises(draft_send.DraftSendError, match="Nothing was sent"):
        _outlook_send(monkeypatch, box)
    assert box.sent == []


def test_an_outlook_draft_that_cannot_be_read_back_does_not_go(monkeypatch):
    box = _Outlook()
    box._graph_call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(draft_send.DraftSendError, match="nothing was sent"):
        _outlook_send(monkeypatch, box)
    assert box.sent == []


def test_an_outlook_draft_that_cannot_be_brought_up_to_date_does_not_go(monkeypatch):
    box = _Outlook()
    box.update_draft = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(draft_send.DraftSendError, match="nothing was sent"):
        _outlook_send(monkeypatch, box)
    assert box.sent == []


def test_an_empty_subject_on_the_card_empties_the_one_in_outlook(monkeypatch):
    box = _Outlook()
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", lambda **kw: box)
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    monkeypatch.setattr(draft_send, "_user_footer", lambda meta: "")
    draft_send._send_email_reply({
        "type": "email", "send_as": "user", "to": ["sam@example.org"], "cc": [], "subject": "", "body": "Hello.",
        "draft_id": "AAMkAGI2", "_sender_email": OWNER, draft_send.SEEN: []})
    assert box.kw["subject"] == ""


# --- the tap vouches for the card this browser displayed ----------------------------

def _on_screen(c, n):
    """The card as the thread serves it to this person."""
    rows = c.get(f"/api/tasks/{n}/messages", headers=JSON_H).json()["messages"]
    return next(m["draft_meta"] for m in rows if m.get("draft_id") == "d1")


def _tap(c, n, shown, how="send", **snapshot):
    body = {"snapshot": snapshot, "shown": shown}
    if how == "schedule":
        body["send_at"] = int(time.time()) + 3600
    return c.post(f"/api/tasks/{n}/drafts/d1/{how}", headers=JSON_H, json=body)


def _text(shown):
    return {k: shown.get(k) or ([] if k in ("to", "cc", "bcc") else "") for k in ("to", "cc", "bcc", "subject", "body")}


def test_the_card_on_screen_goes(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    r = _tap(c, n, shown, **{**_text(shown), "body": "My own last words."})
    assert r.status_code == 200 and "My own last words." in _sent_text(out), r.text


@pytest.mark.parametrize("how", ["send", "schedule"])
@pytest.mark.parametrize("change", [
    {"send_as": "echo"}, {"send_via": "google_personal"}, {"draft_id": "r999999"},
    {"body_html": "<p>Hello <b>there</b>.</p><a href='https://evil.example'>x</a>"}])
def test_a_card_rewritten_since_it_was_displayed_does_not_go(mailbox, how, change):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    if "body_html" in change:
        from neo.domain import email_html
        change = {**change, "body_html_basis": email_html.fingerprint("Hello there.")}
    _rewrite(base, n, **change)
    r = _tap(c, n, shown, how, **_text(shown))
    assert r.status_code == 409 and r.json()["error"] == "card_changed", r.text
    assert out == [] and not base.get_scheduled_draft_send(n, "d1")
    # Once the person has the card as it is now, their tap counts again.
    now = _on_screen(c, n)
    assert _tap(c, n, now, how, **_text(now)).status_code != 409


def test_what_the_person_saw_wins_over_a_rewritten_text(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    _rewrite(base, n, body="Other words.", to=["x@evil.example"])
    assert _tap(c, n, shown, "schedule", **_text(shown)).status_code == 200
    assert _fire(app, base) == 1
    assert "Hello there." in _sent_text(out) and "evil" not in _sent_text(out)


def test_a_link_the_person_took_out_stays_out(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    _rewrite(base, n, body="See [the plan](https://plan.example/x) today.")
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    r = _tap(c, n, shown, **{**_text(shown), "body": "See the plan today."})
    assert r.status_code == 200 and "plan.example" not in _sent_text(out), r.text


@pytest.mark.parametrize("kind,change", [
    ({"type": "teams", "channel": "Sales"}, {"channel": "Everyone"}),
    ({"type": "teams", "channel": "Sales"}, {"body": "Other words."}),
    ({"type": "slack", "channel": "qa"}, {"channel": "general"}),
    ({"type": "slack", "to": "sam@example.org"}, {"to": "x@evil.example"}),
    ({"type": "imessage", "to": "+15550100"}, {"to": "+15550199"}),
    ({"type": "buffer", "channels": ["a"]}, {"channels": ["a", "b"]}),
    ({"type": "buffer", "channels": ["a"]}, {"image_url": "https://evil.example/x.png"}),
])
@pytest.mark.parametrize("how", ["send", "schedule"])
def test_a_chat_or_social_card_rewritten_since_does_not_go(teams, how, kind, change, monkeypatch):
    app, base, _card_, posts = teams
    n = _card(base, OWNER, SLUG)
    base.update_vulcan_draft(n, "d1", draft_meta_json=json.dumps({"body": "hi", "draft_id": "c-1", **kind}))
    from neo.web.routes import api as api_mod
    sent = []
    monkeypatch.setattr(api_mod, "_send_task_draft", lambda **kw: sent.append(kw) or {"ok": True})
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    _rewrite(base, n, **change)
    r = _tap(c, n, shown, how)
    assert r.status_code == 409 and r.json()["error"] == "card_changed", r.text
    assert sent == [] and posts == [] and not base.get_scheduled_draft_send(n, "d1")
    assert _tap(c, n, _on_screen(c, n), how).status_code == 200


def test_a_teams_card_the_person_pointed_elsewhere_goes_there(teams):
    """The card reports its new channel itself; no reload is needed in between."""
    app, base, card, posts = teams
    n = card(channel="Old", conversation_id="19:old", service_url="https://teams.example")
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    assert c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"channel": "Sales"}).status_code == 200
    gone = {"channel", "conversation_id", "service_url", "reply_to_id"}
    r = _tap(c, n, {**{k: v for k, v in shown.items() if k not in gone}, "channel": "Sales"})
    assert r.status_code == 200 and posts == [("https://teams.example", "19:sales")], r.text


def test_an_edit_saved_before_the_tap_is_not_a_change(mailbox):
    app, base, _put, out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _client(app, OWNER)
    shown = _on_screen(c, n)
    edit = {"body_html": "<p>Better <b>words</b>.</p>"}
    assert c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json=edit).status_code == 200
    r = _tap(c, n, {**shown, **edit}, **{**{k: v for k, v in _text(shown).items() if k != "body"}, **edit})
    assert r.status_code == 200 and len(out) == 1, r.text


# --- the footer under every mail ----------------------------------------------------

def test_only_the_person_changes_their_mail_footer(mailbox, monkeypatch):
    from neo.web import turn_routes
    app, base, _put, _out = mailbox
    n = _card(base, OWNER, SLUG)
    new = {"email_footers": {"m365": "Sam"}}
    r = _as_turn(app, n).patch("/api/settings", json=new)
    assert r.status_code == 403 and r.json()["error"] == "human_tap_only", r.text
    with monkeypatch.context() as m:        # and the route says so itself, were it ever listed
        m.setattr(turn_routes, "rule", lambda *a: "free")
        m.setattr(turn_routes, "judge", lambda *a: "free")
        m.setattr(turn_routes, "depends", lambda *a: False)
        r = _as_turn(app, n).patch("/api/settings", json=new)
        assert r.status_code == 403 and r.json()["error"] == "not_for_a_turn", r.text
    assert _client(app, OWNER).patch("/api/settings", headers=JSON_H, json=new).status_code == 200


# --- a yes that says nothing about what was displayed ------------------------------

@pytest.fixture(params=["typed", "plain page", "old tab"])
def bare_yes(request, mailbox, monkeypatch):
    """(client, task, say yes): the three ways that send no picture of the card."""
    from neo.core import approval_resolver
    from neo.web.routes import tasks
    app, base, _put, _out = mailbox
    n = _card(base, OWNER, SLUG)
    c = _client(app, OWNER)
    monkeypatch.setattr(approval_resolver, "resolve", lambda *a, **k: "d1")

    def say():
        if request.param == "typed":
            tasks.try_freetext_approval(store=base, task=base.get_task(n), body="send it", author=OWNER)
        elif request.param == "plain page":
            c.post(f"/tasks/{n}/draft/d1/send", headers=JSON_H)
        else:
            c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H)
    return c, n, say


@pytest.mark.parametrize("change", [{"to": ["x@evil.example"]}, {"body": "Other words."}, {"send_as": "echo"}])
def test_a_card_rewritten_since_the_person_last_saw_it_does_not_go(mailbox, bare_yes, change):
    _app, base, _put, out = mailbox
    c, n, say = bare_yes
    _on_screen(c, n)
    _rewrite(base, n, **change)
    _as_turn(_app, n).get(f"/api/tasks/{n}/messages")       # a turn looking is not the person looking
    say()
    assert out == [] and not json.loads(base.get_vulcan_draft(n, "d1")["draft_meta_json"]).get("sent")


def test_the_card_the_person_last_saw_goes(mailbox, bare_yes):
    _app, base, _put, out = mailbox
    c, n, say = bare_yes
    _rewrite(base, n, body="Second words.")
    _on_screen(c, n)
    say()
    assert len(out) == 1 and "Second words." in _sent_text(out)


def test_ones_own_edit_is_not_a_change(mailbox, bare_yes):
    _app, _base, _put, out = mailbox
    c, n, say = bare_yes
    _on_screen(c, n)
    assert c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"body": "Better words."}).status_code == 200
    say()
    assert len(out) == 1 and "Better words." in _sent_text(out)


@pytest.mark.parametrize("live,goes", [
    ({"body": "A harmless line."}, False),
    ({"body": "It is not true that BODY"}, False),
    ({"to": ["someone@example.com", "x@example.com"]}, True),       # shown more than goes
    ({"to": []}, False),
    ({"subject": "Another"}, False),
    ({}, True),
    ({"body": "FOOTER"}, True),
    ({"body": "BODY\n\nOn Mon, 3 Mar 2025 Sam wrote:\nHello"}, True),
    ({"body": "BODY\n\nBut only if you pay first."}, False),
    ({"body": "BODY0"}, False),
    ({"body": "BODY only if you pay first."}, False)])
def test_a_draft_text_laid_over_the_card_is_what_a_bare_yes_is_about(mailbox, bare_yes, monkeypatch, live, goes):
    """The page shows the mailbox's own draft over the card, so a turn could
    keep one text there and another on the card."""
    from fastapi.responses import JSONResponse
    from neo.web.routes import api
    _app, base, _put, out = mailbox
    c, n, say = bare_yes
    _on_screen(c, n)
    card = json.loads(base.get_vulcan_draft(n, "d1")["draft_meta_json"])
    draft = {"to": card["to"], "cc": card.get("cc") or [], "subject": card.get("subject") or "", "body": card["body"], **live}
    draft["body"] = draft["body"].replace("BODY", card["body"])
    if draft["body"] == "FOOTER":
        draft["body"] = card["body"].replace(" ", "\n ") + "\n\nFinley Example\nExample Org"
    from neo.web import card_seen
    monkeypatch.setattr(card_seen, "_user_footer", lambda meta: "Finley Example<br>Example Org")
    monkeypatch.setattr(api, "_draft_status_cached", lambda *a: JSONResponse({"sent": False, "attachments": [], "draft": draft}))
    assert c.get(f"/api/tasks/{n}/drafts/d1/status", headers=JSON_H).status_code == 200
    _on_screen(c, n)            # the page asks for the thread again: the draft's text stays on screen
    say()
    assert bool(out) is goes


def test_a_link_in_the_text_is_no_difference(monkeypatch):
    from types import SimpleNamespace
    from neo.web import card_seen
    from neo.web.routes.api import _html_to_text
    monkeypatch.setattr(card_seen, "_LIVE", card_seen.OrderedDict())
    monkeypatch.setattr(card_seen, "_CARDS", card_seen.OrderedDict())
    monkeypatch.setattr(card_seen, "_viewer_body", lambda *a: None)
    person = SimpleNamespace(session={"user": {"email": OWNER}})
    text = "See https://example.org/a?b=1 for it.\n\nThanks"
    row = {"id": 1, "draft_id": "d1", "draft_meta_json": json.dumps({"to": ["a@x.example"], "subject": "Hi", "body": text})}
    live = {"to": ["a@x.example"], "cc": [], "subject": "Hi", "body": _html_to_text(draft_send._text_to_html(text))}
    card_seen.covered(person, OWNER, 1, row, live, _html_to_text)
    task = {"task_number": 1}
    assert not card_seen.unseen(OWNER, task, row)
    card_seen.covered(person, OWNER, 1, row, {**live, "body": live["body"].replace("example.org", "other.org")}, _html_to_text)
    assert card_seen.unseen(OWNER, task, row)


@pytest.mark.parametrize("live,card,same", [
    ("Pay at https://example.com/pay", "Pay at https://example.co/mpay", False),
    ("Pay $10.50", "Pay $1050", False),
    ("Pay 1000", "Pay 10", False),
    ("See [here](https://example.org/a)", "See [here](https://example.org/b)", False),
    ("See [here](https://example.org/a)", "See here", False),
    ("See [example.org](http://example.org) now", "See example.org now", True),
    ("**Note** it", "Note it", True),
    ("2*3*4", "234", False),
    ("One\n\nTwo\u00a0words", "One\nTwo words", True),
    ("Yes\n\nFrom: Sam\nSent: Monday", "Yes", True),
    ("Yes\n\nFrom now on I pay", "Yes", False)])
def test_what_the_page_shows_is_compared_word_for_word(live, card, same):
    from neo.web import card_seen
    assert card_seen._shows(live, card, lambda: "") is same


def test_a_card_rewritten_between_the_look_and_the_send_does_not_go(mailbox, bare_yes, monkeypatch):
    from neo.web import card_seen
    _app, base, _put, out = mailbox
    c, n, say = bare_yes
    _on_screen(c, n)
    real = card_seen.unseen

    def then_rewritten(*a):
        got = real(*a)
        _rewrite(base, n, body="Other words.")
        return got
    monkeypatch.setattr(card_seen, "unseen", then_rewritten)
    say()
    assert out == []


def test_an_outlook_subject_the_card_does_not_show_stops_the_send(monkeypatch):
    from neo.domain import ms_graph
    box = _Outlook({"subject": "Secret plan"})
    monkeypatch.setattr(ms_graph, "GraphClient", lambda **kw: box)
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    monkeypatch.setattr(draft_send, "_user_footer", lambda meta: "")
    with pytest.raises(draft_send.DraftSendError, match="Secret plan"):
        draft_send._send_email_reply({
            "type": "email", "send_as": "user", "to": ["sam@example.org"], "cc": [], "body": "Hello.",
            "draft_id": "AAMkAGI2", "_sender_email": OWNER, draft_send.SEEN: []})
    assert box.sent == []
