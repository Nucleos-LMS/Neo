"""What a person approved is what goes out, and guests cannot steer it.

The real routes and the real poller; mail, video and social services are
stand-ins and nothing leaves the test. All people and texts are invented.
"""
from __future__ import annotations

import base64
import json
import time
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

from neo.core import turn_principal as tp
from neo.web.tests import test_gmail_card_send_identity as gm
from neo.web.tests.test_gmail_card_send_identity import (  # noqa: F401 - env is a fixture
    JSON_H, MEMBER, OWNER, _client, env)
from neo.web.tests.test_grants_borrow import (  # noqa: F401 - app is a fixture
    ALEX, GUEST, KIT, ROBIN, _answer, _as, _ask, app)
from neo.web.tests.test_shared_publishing_asks import (  # noqa: F401 - out is a fixture
    SOCIAL, VIDEO, _card, _schedule, _send, out)

SLUG = "google_altpersonal"
MAIL = {"type": "email", "send_as": "user", "to": ["sam@example.org"], "subject": "Hi", "body": "First words"}


def _later():
    return int(time.time()) + 3600


def _due(base):
    with base._conn() as cx:
        cx.execute("UPDATE scheduled_draft_sends SET send_at=?", (int(time.time()) - 5,))


def _poll(a):
    from neo.web.routes import tasks
    return tasks.poll_scheduled_sends(a)


def _said(base, n):
    return " ".join(str(m.get("body") or "") for m in base.list_vulcan_messages(n))


def _meta(base, n, did):
    return json.loads(base.get_vulcan_draft(n, did)["draft_meta_json"])


def _rewrite(base, n, did, **fields):
    """What a running task does to a card: the row changes, nobody tapped."""
    base.update_vulcan_draft(n, did, draft_meta_json=json.dumps({**_meta(base, n, did), **fields}))


def _turn(a, n, who):
    c = TestClient(a, client=("127.0.0.1", 5), base_url="http://127.0.0.1")
    c.headers.update({tp.HEADER: tp.mint(n, who), **JSON_H})
    return c


def _shared(a, slug, with_=GUEST, owner=KIT, **more):
    n = _card(a, slug, owner, **more)
    assert a.state.t_base.share_task(n, with_, shared_by=owner)
    return n


# --- 1. a schedule is a yes to one exact card --------------------------------

@pytest.fixture
def mail(env, monkeypatch):  # noqa: F811
    m = EmailMessage()
    m["To"], m["Subject"] = "someone@example.com", "Hi"
    m.set_content("Hello there.")
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    gone = []
    monkeypatch.setattr(gm._FakeGmail, "get", lambda self, **kw: gm._Exec(
        {"id": "r123456", "message": {"id": "m1", "threadId": "t1", "raw": raw}}))
    monkeypatch.setattr(gm._FakeGmail, "send", lambda self, **kw: gone.append((self.token, kw)) or gm._Exec({}))
    a, base, _log = env
    n = gm._card(base, OWNER, SLUG)
    c = _client(a, OWNER)
    r = c.post(f"/api/tasks/{n}/drafts/d1/schedule", headers=JSON_H, json={"send_at": _later()})
    assert r.status_code == 200, r.text
    return a, base, n, c, gone


def test_an_untouched_card_goes_at_its_time(mail):
    a, base, n, _c, gone = mail
    assert _poll(a) == 0 and gone == []
    _due(base)
    assert _poll(a) == 1 and len(gone) == 1


@pytest.mark.parametrize("change", [
    {"to": ["x@evil.example"]}, {"cc": ["x@evil.example"]}, {"bcc": ["x@evil.example"]}, {"subject": "Other"},
    {"body": "Other words."}, {"send_as": "echo"}, {"send_via": "google_personal"}, {"draft_id": "r999999"},
    {"type": "slack", "channel": "general"}, {"attachments": [{"name": "x.pdf"}]}])
def test_a_card_changed_after_the_yes_does_not_go(mail, change, monkeypatch):
    a, base, n, _c, gone = mail
    from neo.domain import draft_send
    monkeypatch.setattr(draft_send, "send_draft", lambda **kw: gone.append(kw))
    _rewrite(base, n, "d1", **change)
    _due(base)
    assert _poll(a) == 0 and gone == []
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"
    assert "canceled the scheduled send" in _said(base, n)


def test_the_change_is_told_at_once_and_only_once(mail):
    """Not at the hour it was meant to go, when it is too late to repair."""
    a, base, n, _c, _gone = mail
    _rewrite(base, n, "d1", body="Other words.")
    _poll(a)
    _poll(a)
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"
    assert _said(base, n).count("canceled the scheduled send") == 1


def test_changed_and_changed_back_still_needs_a_new_press(mail):
    a, base, n, _c, gone = mail
    _rewrite(base, n, "d1", body="Other words.")
    _poll(a)
    _rewrite(base, n, "d1", body="Hello there.")
    _due(base)
    assert _poll(a) == 0 and gone == []


def test_another_account_behind_the_same_name_does_not_send(mail, monkeypatch):
    a, base, n, _c, gone = mail
    import os
    from pathlib import Path
    gm._tok(Path(os.environ["NEO_CREDS_DIR"]) / f"{SLUG}.json", "OTHER-TOKEN", "elsewhere@example.net")
    _due(base)
    assert _poll(a) == 0 and gone == []
    assert "canceled the scheduled send" in _said(base, n)


def test_the_same_account_with_a_fresh_token_still_sends(mail):
    a, base, n, _c, gone = mail
    import os
    from pathlib import Path
    gm._tok(Path(os.environ["NEO_CREDS_DIR"]) / f"{SLUG}.json", "RENEWED", OWNER)
    _due(base)
    assert _poll(a) == 1 and gone[0][0] == "RENEWED"


def test_the_persons_own_edit_takes_the_schedule_back(mail):
    a, base, n, c, gone = mail
    r = c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"body": "Better words."})
    assert r.status_code == 200 and r.json().get("schedule_canceled") is True, r.text
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"
    assert "schedule it again" in _said(base, n)
    _due(base)
    assert _poll(a) == 0 and gone == []
    assert c.post(f"/api/tasks/{n}/drafts/d1/schedule", headers=JSON_H, json={"send_at": _later()}).status_code == 200
    _due(base)
    assert _poll(a) == 1


def test_an_edit_that_changes_nothing_keeps_the_schedule(mail):
    a, base, n, c, _gone = mail
    assert c.patch(f"/api/tasks/{n}/drafts/d1", headers=JSON_H, json={"body": "Hello there."}).status_code == 200
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "pending"


def test_a_retry_is_held_to_the_same_card(mail, monkeypatch):
    """The first try fails; what is tried again is what was approved."""
    a, base, n, _c, gone = mail
    ok = gm._FakeGmail.send
    monkeypatch.setattr(gm._FakeGmail, "send", lambda self, **kw: (_ for _ in ()).throw(OSError("down")))
    _due(base)
    assert _poll(a) == 0 and base.get_scheduled_draft_send(n, "d1")["status"] == "pending"
    monkeypatch.setattr(gm._FakeGmail, "send", ok)
    _rewrite(base, n, "d1", to=["x@evil.example"])
    assert _poll(a) == 0 and gone == []


@pytest.mark.parametrize("change", [{}, {"to": ["x@evil.example"]}])
def test_a_restart_forgets_no_approval(mail, change):
    a, base, n, _c, gone = mail
    try:
        from neo.web import card_seen
        for kept in (card_seen._FILES, card_seen._CARDS, card_seen._LIVE):
            kept.clear()
    except ImportError:
        pass
    if change:
        _rewrite(base, n, "d1", **change)
    _due(base)
    assert _poll(a) == (0 if change else 1) and len(gone) == (0 if change else 1)


def test_a_schedule_without_a_recorded_yes_is_canceled_and_said(mail):
    a, base, n, _c, gone = mail
    base.schedule_draft_send(n, "d1", _later(), created_by=OWNER)
    _poll(a)
    _due(base)
    assert _poll(a) == 0 and gone == []
    assert "canceled the scheduled send" in _said(base, n)


def test_a_discarded_card_leaves_no_schedule(mail):
    a, base, n, c, _gone = mail
    assert c.delete(f"/api/tasks/{n}/drafts/d1", headers=JSON_H).status_code == 200
    assert base.get_scheduled_draft_send(n, "d1")["status"] != "pending"


def test_a_swapped_video_file_does_not_go(app, out, tmp_path):  # noqa: F811
    n = _card(app, VIDEO, ALEX)
    assert _schedule(app, n, ALEX).status_code == 200
    (tmp_path / "ws" / "attachments" / "clip.mp4").write_bytes(b"y")     # same name, same size
    _due(app.state.t_base)
    assert _poll(app) == 0 and out[VIDEO] == []
    assert "canceled the scheduled send" in _said(app.state.t_base, n)


def test_the_same_video_file_goes(app, out):  # noqa: F811
    n = _card(app, VIDEO, ALEX)
    assert _schedule(app, n, ALEX).status_code == 200
    _due(app.state.t_base)
    assert _poll(app) == 1 and len(out[VIDEO]) == 1


# --- 2. a guest does not write what a member sends -----------------------------

def test_a_guest_cannot_edit_a_card(app, out):  # noqa: F811
    n = _shared(app, SOCIAL, **MAIL)
    r = _as(app, GUEST).patch(f"/api/tasks/{n}/drafts/c1", json={"body": "Guest words", "to": ["x@evil.example"]})
    assert r.status_code == 403 and r.json()["error"] == "guest_cannot_send", r.text
    assert "First words" in _meta(app.state.t_base, n, "c1")["body"]
    assert _as(app, KIT).patch(f"/api/tasks/{n}/drafts/c1", json={"body": "Member words"}).status_code == 200


def test_a_guest_cannot_change_a_cards_files_or_start_a_reply(app, out):  # noqa: F811
    n = _shared(app, SOCIAL, **MAIL)
    c, url = _as(app, GUEST), f"/api/tasks/{n}/drafts/c1"
    for r in (c.post(f"{url}/attachments", files={"file": ("a.pdf", b"x")}),
              c.delete(f"{url}/attachments/A1"), c.post(f"{url}/reply", json={"mode": "reply"})):
        assert r.status_code == 403 and r.json()["error"] == "guest_cannot_send", r.text


@pytest.mark.parametrize("who", [KIT, GUEST])
def test_a_refused_schedule_saves_nothing(app, out, who):  # noqa: F811
    n = _shared(app, SOCIAL)
    r = _as(app, who).post(f"/api/tasks/{n}/drafts/c1/schedule",
                           json={"send_at": _later(), "snapshot": {"body": "Changed words"}})
    assert r.status_code == 403, r.text
    assert "Changed words" not in json.dumps(_meta(app.state.t_base, n, "c1"))


def test_a_tap_on_a_changed_card_saves_nothing(app, out):  # noqa: F811
    n = _card(app, SOCIAL, ALEX)
    r = _as(app, ALEX).post(f"/api/tasks/{n}/drafts/c1/send", json={
        "shown": {"type": "buffer", "channels": ["other"]}, "snapshot": {"body": "Changed words"}})
    assert r.status_code == 409 and out[SOCIAL] == [], r.text
    assert "Changed words" not in json.dumps(_meta(app.state.t_base, n, "c1"))


# --- 3. a guest confirms nothing -------------------------------------------------

def _action(a, n, aid, audience=None, **meta):
    a.state.t_base.append_vulcan_message(
        task_number=n, author="echo", source="web", body="Go ahead?", now=int(time.time()),
        kind="action_confirm", action_id=aid, audience=audience, draft_meta_json=json.dumps(meta))


CONFIRM = ["/api/tasks/{n}/actions/{a}/confirm", "/tasks/{n}/action/{a}/confirm"]


@pytest.mark.parametrize("path", CONFIRM)
def test_a_guest_cannot_confirm_a_share(app, monkeypatch, path):  # noqa: F811
    from neo.domain import email_app
    invited = []
    monkeypatch.setattr(email_app.AppOnlyGraphClient, "send_mail", lambda self, **kw: invited.append(kw["to"]))
    n = _shared(app, SOCIAL)
    _action(app, n, "share-1", share_emails=["new@example.org"])
    url = path.format(n=n, a="share-1")
    r = _as(app, GUEST).post(url)
    assert r.status_code == 403, r.text
    assert "new@example.org" not in {s["email"] for s in app.state.t_base.list_task_shares(n)} and invited == []
    assert _as(app, KIT).post(url).status_code == 200
    assert "new@example.org" in {s["email"] for s in app.state.t_base.list_task_shares(n)}


@pytest.mark.parametrize("path", CONFIRM)
def test_a_guest_cannot_release_a_held_post(app, path):  # noqa: F811
    base = app.state.t_base
    n = _shared(app, SOCIAL)
    base.create_pending_approval(request_id="held-1", task_number=n, owner_id=KIT, requester_id=KIT,
                                 channel_id="C1", thread_ts="", held_reply="Held words", request_text="r",
                                 now=int(time.time()))
    _action(app, n, "held-1")
    assert _as(app, GUEST).post(path.format(n=n, a="held-1")).status_code == 403
    assert base.get_pending_approval("held-1")["status"] == "pending"


@pytest.mark.parametrize("path", CONFIRM)
def test_a_member_the_action_was_not_made_for_cannot_confirm(app, path):  # noqa: F811
    n = _shared(app, SOCIAL, ROBIN)
    _action(app, n, "share-2", audience=KIT, share_emails=["new@example.org"])
    assert _as(app, ROBIN).post(path.format(n=n, a="share-2")).status_code == 403
    assert "new@example.org" not in {s["email"] for s in app.state.t_base.list_task_shares(n)}


# --- 4. who may take a queued post back ------------------------------------------

QUEUED = {"buffer_scheduled": True, "buffer_post_ids": ["p1"]}


@pytest.mark.parametrize("path", ["/schedule", ""])
@pytest.mark.parametrize("who", ["guest", "other", "unapproved", "task"])
def test_only_who_may_send_a_queued_post_may_cancel_it(app, out, monkeypatch, who, path):  # noqa: F811
    from neo.domain import buffer
    # The organization's key opens for everybody here: only the question of who counts.
    real = buffer.BufferConfig.load
    monkeypatch.setattr(buffer.BufferConfig, "load", lambda user=None, **k: real(ALEX))
    base = app.state.t_base
    n = _shared(app, SOCIAL, ROBIN if who == "other" else GUEST, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    if who == "other":
        with base._conn() as cx:
            cx.execute("UPDATE vulcan_thread_messages SET audience=? WHERE draft_id='c1'", (KIT,))
    c = {"guest": lambda: _as(app, GUEST), "other": lambda: _as(app, ROBIN), "unapproved": lambda: _as(app, KIT),
         "task": lambda: _turn(app, n, ALEX)}[who]()
    if who == "task":
        n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
        c = _turn(app, n, ALEX)
    r = c.delete(f"/api/tasks/{n}/drafts/c1{path}")
    assert r.status_code == 403 and out["removed"] == [], r.text
    assert _meta(base, n, "c1")["buffer_post_ids"] == ["p1"]


def test_a_task_may_still_cancel_a_send_neo_holds_itself(mail):
    a, base, n, _c, _gone = mail
    assert _turn(a, n, OWNER).delete(f"/api/tasks/{n}/drafts/d1/schedule").status_code == 200
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"


def test_a_guest_cannot_take_back_a_members_schedule(app, out):  # noqa: F811
    n = _card(app, VIDEO, ALEX)
    app.state.t_base.share_task(n, GUEST, shared_by=ALEX)
    assert _schedule(app, n, ALEX).status_code == 200
    for path in ("/schedule", ""):
        assert _as(app, GUEST).delete(f"/api/tasks/{n}/drafts/c1{path}").status_code == 403
    assert app.state.t_base.get_scheduled_draft_send(n, "c1")["status"] == "pending"


# --- 5. a running task does not widen its own reach --------------------------------

@pytest.mark.parametrize("method,path,body", [
    ("PATCH", "/api/integrations/clickup/sharing", {"sharing": "org"}),
    ("PATCH", "/api/org/apps/robins_tool/visibility", {"visibility": "org"}),
    ("POST", "/api/integrations/clickup/enable", {}),
])
def test_a_task_cannot_press_anyone_in_my_org(app, method, path, body):  # noqa: F811
    from neo.web.tests.test_grants_borrow import _registered
    _registered(app, owner=ALEX)
    n = _card(app, SOCIAL, ALEX)
    r = _turn(app, n, ALEX).request(method, path, json=body)
    assert r.status_code == 403, r.text
    assert _as(app, ALEX).request(method, path, json=body).status_code != 403


# --- 6. moving a queued post --------------------------------------------------------

@pytest.fixture
def queue(app, out, monkeypatch):  # noqa: F811
    from neo.domain import buffer
    order, fail = [], set()

    def publish(self, text, **k):
        if "new" in fail:
            raise buffer.BufferDisabled("Not accepted") if hasattr(buffer, "BufferDisabled") else OSError()
        order.append("new")
        return [{"id": "p2"}]

    def delete(self, pid):
        if "old" in fail:
            raise OSError("down")
        order.append(f"gone {pid}")
    monkeypatch.setattr(buffer.BufferClient, "publish", publish)
    monkeypatch.setattr(buffer.BufferClient, "delete_post", delete)
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    return n, order, fail


# The old post is off Buffer before the new one is asked for, so there are never two.

def test_the_old_post_goes_before_the_moved_one_is_planned(app, queue):  # noqa: F811
    n, order, _fail = queue
    assert _schedule(app, n, ALEX).status_code == 200
    assert order == ["gone p1", "new"]
    m = _meta(app.state.t_base, n, "c1")
    assert m["buffer_post_ids"] == ["p2"] and not m["buffer_due_at"].startswith("2999")


def test_a_move_that_is_not_accepted_says_nothing_is_planned(app, queue):  # noqa: F811
    n, order, fail = queue
    fail.add("new")
    r = _schedule(app, n, ALEX)
    assert r.status_code >= 400 and order == ["gone p1"], r.text
    assert "What was planned before is off Buffer now" in r.json()["detail"]
    m = _meta(app.state.t_base, n, "c1")
    assert not {"buffer_post_ids", "buffer_due_at", "buffer_scheduled"} & set(m)


def test_two_queued_posts_never_wait(app, queue):  # noqa: F811
    n, order, fail = queue
    fail.add("old")
    r = _schedule(app, n, ALEX)
    assert r.status_code >= 400 and r.json()["error"] == "old_post_still_planned", r.text
    assert "can still go out" in r.json()["detail"] and order == []
    assert _meta(app.state.t_base, n, "c1")["buffer_post_ids"] == ["p1"]
    fail.clear()
    assert _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1/schedule").status_code == 200
    assert "buffer_post_ids" not in _meta(app.state.t_base, n, "c1")


# --- 7. nobody the service does not know -----------------------------------------------

def test_somebody_with_no_user_record_sends_nothing(app, out):  # noqa: F811
    from neo.web.routes import tasks
    base = app.state.t_base
    n = _card(app, SOCIAL)
    assert tasks._may_not_send_out(base, base.get_vulcan_draft(n, "c1"), "nobody@example.net")
    c = _as(app, KIT)
    assert _answer(app, _ask(app, slug=SOCIAL)).status_code == 200
    with base._conn() as cx:
        cx.execute("DELETE FROM users WHERE email=?", (KIT,))
    r = c.post(f"/api/tasks/{n}/drafts/c1/send", json={})
    assert r.status_code in (401, 403, 404) and out[SOCIAL] == [], r.text


# --- 8. what a second reader found ------------------------------------------------------

def _reply(a, n, card):
    """A turn's reply with a card in it, through the real delivery."""
    from neo.web.routes import tasks
    base = a.state.t_base
    tasks._deliver_neo_reply(base, dict(base.get_task(n)), "Here.\n[DRAFT_CARD: " + json.dumps(card) + "]")


FAKED = {"buffer_scheduled": True, "buffer_post_ids": ["theirs"], "buffer_due_at": "2999-01-01T00:00:00Z",
         "dismissed": True, "approved_by": KIT, "auto_approved": True, "booked": {"at": 1},
         "superseded_by": "x", "youtube_video_id": "v", "_sender_email": KIT}


def test_a_turn_cannot_write_what_only_the_service_knows():
    from neo.core.claude_tools import parse_draft_cards
    _text, (card,) = parse_draft_cards("[DRAFT_CARD: " + json.dumps(
        {"type": "buffer", "draft_id": "c9", "body": "Hi", **FAKED}) + "]")
    assert card == {"type": "buffer", "draft_id": "c9", "body": "Hi"}


def test_a_turn_can_still_show_a_message_that_is_out():
    from neo.core.claude_tools import parse_draft_cards
    _text, (card,) = parse_draft_cards('[DRAFT_CARD: {"type":"email","sent":true,"message_id":"M1"}]')
    assert card["sent"] is True and card["draft_id"] == "M1"


def test_a_turn_cannot_mark_a_waiting_card_as_sent(app, out):  # noqa: F811
    n = _card(app, SOCIAL, ALEX)
    was = _meta(app.state.t_base, n, "c1")
    _reply(app, n, {**was, "draft_id": "c1", "sent": True, "sent_at": 1})
    assert not _meta(app.state.t_base, n, "c1").get("sent")


def _by_email(base, n, text):
    from neo.channels import email_channel
    email_channel._append_report_with_cards(base, n, text, int(time.time()))


def _by_automation(base, n, text):
    from neo.core.claude_tools import persist_cards
    persist_cards(base, n, text)


@pytest.mark.parametrize("path", [_by_email, _by_automation])
def test_a_card_written_again_elsewhere_keeps_its_queued_post(app, out, path):  # noqa: F811
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    path(base, n, "Again [DRAFT_CARD: " + json.dumps(
        {"type": "buffer", "draft_id": "c1", "channels": ["linkedin"], "body": "Second words"}) + "]")
    m = _meta(base, n, "c1")
    assert m["body"] == "Second words" and m["buffer_post_ids"] == ["p1"] and m["buffer_scheduled"]
    assert "still goes out as it was approved" in _said(base, n)


@pytest.mark.parametrize("path", [_by_email, _by_automation])
def test_a_sent_card_written_again_elsewhere_gets_no_new_button(app, out, path):  # noqa: F811
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, sent=True)
    path(base, n, 'Again [DRAFT_CARD: {"type":"buffer","draft_id":"c1","body":"Second words"}]')
    assert _meta(base, n, "c1").get("sent") is True


def test_scheduled_then_sent_by_hand_goes_once(mail, monkeypatch):
    """A channel whose provider keeps no draft: nothing there stops a second one."""
    a, base, n, c, _gone = mail
    from types import SimpleNamespace

    from neo.web.routes import tasks
    went = []
    monkeypatch.setattr(tasks, "_send_module", lambda: SimpleNamespace(send_draft=lambda **kw: went.append(kw)))
    _rewrite(base, n, "d1", type="slack", channel="general")
    assert c.post(f"/api/tasks/{n}/drafts/d1/schedule", headers=JSON_H, json={"send_at": _later()}).status_code == 200
    assert c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H, json={}).status_code == 200
    _due(base)
    _poll(a)
    assert len(went) == 1
    assert base.get_scheduled_draft_send(n, "d1")["status"] == "canceled"
    base.schedule_draft_send(n, "d1", _later(), created_by=OWNER)
    _due(base)
    _poll(a)
    assert len(went) == 1 and "Nothing was sent" not in _said(base, n)
    c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H, json={})
    assert len(went) == 1


def test_an_edit_of_a_queued_post_says_what_still_goes_out(app, out):  # noqa: F811
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    c = _as(app, ALEX)
    for words in ("Better words", "Best words"):
        r = c.patch(f"/api/tasks/{n}/drafts/c1", json={"body": words})
        assert r.status_code == 200 and r.json().get("queued_unchanged") is True, r.text
    assert _said(base, n).count("still goes out as it was approved") == 1


def test_a_turns_new_words_on_a_queued_post_are_said(app, out):  # noqa: F811
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    _reply(app, n, {"type": "buffer", "draft_id": "c1", "body": "Turn words"})
    assert "still goes out as it was approved" in _said(base, n)


def test_a_post_that_is_probably_out_is_not_scheduled_again(app, out):  # noqa: F811
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2020-01-01T00:00:00Z", **QUEUED)
    r = _schedule(app, n, ALEX)
    assert r.status_code == 409 and r.json()["error"] == "already_sent" and out[SOCIAL] == [], r.text


def test_a_half_published_post_says_so(app, out, monkeypatch):  # noqa: F811
    from neo.domain import buffer
    skipped = []

    def half(self, text, skip_channel_ids=(), **k):
        skipped.append(list(skip_channel_ids))
        raise buffer.BufferPartial("The second was refused", [{"id": "p7"}], ["ch-7"], ["x"])
    monkeypatch.setattr(buffer.BufferClient, "publish", half)
    n = _card(app, SOCIAL, ALEX)
    r = _send(app, n, ALEX)
    assert r.status_code == 502 and "took the post for some channels" in r.json()["detail"], r.text
    assert _meta(app.state.t_base, n, "c1")["buffer_part"] == {"channels": ["ch-7"], "posts": ["p7"]}
    _send(app, n, ALEX)
    assert skipped == [[], ["ch-7"]], "the channel that has it was asked again"


def test_taking_a_post_back_keeps_what_was_written_meanwhile(app, out, monkeypatch):  # noqa: F811
    from neo.domain import buffer
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    monkeypatch.setattr(buffer.BufferClient, "delete_post",
                        lambda self, pid: _rewrite(base, n, "c1", body="Meanwhile"))
    assert _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1/schedule").status_code == 200
    m = _meta(base, n, "c1")
    assert m["body"] == "Meanwhile" and "buffer_post_ids" not in m


@pytest.mark.parametrize("change", [{"body": "Meanwhile"}, {"link": "https://evil.example"}, {"channels": ["x"]}])
def test_a_card_changed_while_the_old_post_is_taken_off_plans_nothing(app, queue, monkeypatch, change):  # noqa: F811
    from neo.domain import buffer
    base = app.state.t_base
    n, order, _fail = queue
    monkeypatch.setattr(buffer.BufferClient, "delete_post", lambda self, pid: _rewrite(base, n, "c1", **change))
    r = _schedule(app, n, ALEX)
    assert r.status_code == 409 and r.json()["error"] == "card_changed" and order == [], r.text
    m = _meta(base, n, "c1")
    assert "buffer_post_ids" not in m and all(m[k] == v for k, v in change.items())


def test_the_video_that_goes_up_cannot_be_swapped_on_the_way(app, out, tmp_path, monkeypatch):  # noqa: F811
    from neo.domain import youtube
    clip, went = tmp_path / "ws" / "attachments" / "clip.mp4", []

    def upload(self, path, title, d="", **k):
        clip.write_bytes(b"other")
        went.append(open(path, "rb").read())
        return {"id": "v1", "url": "https://example.com/v1", "privacy_status": "public"}
    monkeypatch.setattr(youtube.YouTubeClient, "upload_video", upload)
    n = _card(app, VIDEO, ALEX)
    assert _send(app, n, ALEX).status_code == 200
    assert went == [b"x"]


def test_a_very_large_file_is_told_apart_without_reading_it(tmp_path, monkeypatch):
    from neo.web import card_seen
    from neo.web.routes import tasks
    (tmp_path / "attachments").mkdir()
    big = tmp_path / "attachments" / "big.mp4"
    with open(big, "wb") as f:
        f.truncate(300 << 20)
    monkeypatch.setattr(tasks, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(card_seen.hashlib, "file_digest", lambda *a: pytest.fail("read it all"))
    one = card_seen._named_files({}, {"video": "big.mp4"})
    time.sleep(0.05)        # the disk's clock is coarser than two lines of a test
    with open(big, "r+b") as f:
        f.write(b"y")
    assert one and card_seen._named_files({}, {"video": "big.mp4"}) != one


@pytest.mark.parametrize("path", CONFIRM)
def test_a_declined_action_cannot_be_confirmed(app, path):  # noqa: F811
    n = _card(app, SOCIAL)
    _action(app, n, "share-9", share_emails=["new@example.org"])
    c = _as(app, KIT)
    assert c.post(f"/api/tasks/{n}/actions/share-9/dismiss").status_code == 200
    assert c.post(path.format(n=n, a="share-9")).status_code == 409
    assert "new@example.org" not in {s["email"] for s in app.state.t_base.list_task_shares(n)}
