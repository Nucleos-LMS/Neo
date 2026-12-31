"""One card, one send, by somebody who may, showing what goes out.

Every way to send a card ends in ``tasks._send_task_draft`` (the web page, a
button in Slack, a planned send, the older route). What must hold for all of
them is tested there, plus the ways that start one. Real app, invented people,
throwaway database, nothing leaves the test.
"""
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from neo.core import card_view, removed_members
from neo.web import card_seen, cut_access, draft_gate
from neo.web.routes import send_answer, tasks
from neo.web.tests.test_removed_member_stays_out import ANN, GOOD, PAT, _browser, _make

GUEST = "gus@corp-b.example"
META = {"type": "email", "to": ["jordan@example.org"], "subject": "Quote", "body": "Hi Jordan"}


@pytest.fixture
def app(monkeypatch, tmp_path):
    return _make(monkeypatch, tmp_path, "org-domain")


@pytest.fixture
def went(monkeypatch):
    """What a send would have put out."""
    out = []
    monkeypatch.setattr(tasks, "_send_module", lambda: SimpleNamespace(
        send_draft=lambda **kw: out.append(kw)))
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: SimpleNamespace(
        get_mail=lambda *_: {}))
    return out


@pytest.fixture
def card(app, went, monkeypatch):
    monkeypatch.setattr(draft_gate, "_WENT_OUT", set())     # each test has its own row 1
    s = app.state.store
    s = getattr(s, "_base", s)
    tn, _ = s.get_or_create_task(
        thread_ts="1790000000.1", session_uuid="u", conversation_id="web", local_task_id="l",
        user_message="hi", now=1, owner_email=PAT)
    # Its owner opened the shared Buffer account to the team. Without that yes
    # nobody else's card goes there: see test_a_shared_account_waits_for_its_owner.
    s.set_connection_sharing("buffer", "org", set_by=ANN)

    def add(did="d1", audience=None, **meta):
        s.append_vulcan_message(
            task_number=tn, author="echo", source="vulcan", kind="draft", draft_id=did, now=2,
            audience=audience, draft_meta_json=json.dumps({**META, **meta}))
        return did

    def send(who=PAT, did="d1", **kw):
        return tasks._send_task_draft(store=s, task=dict(s.get_task(tn)), draft_id=did,
                                      sender_email=who, **kw)

    return SimpleNamespace(store=s, tn=tn, add=add, send=send,
                           meta=lambda did="d1": json.loads(
                               s.get_vulcan_draft(tn, did)["draft_meta_json"]))


def _guest(store):
    store.upsert_user(GUEST, "gus", "google")
    store.set_user_role(GUEST, "guest")


def _remove(store, email=PAT):
    store.remove_user(email)


# --- who -------------------------------------------------------------------

def test_a_card_for_one_person_is_not_sent_by_another(card, went):
    card.add(audience=ANN)
    assert card.send(PAT)["error"] == "not_card_audience" and went == []
    assert card.send(ANN)["ok"] and len(went) == 1


def test_a_removed_person_sends_nothing(card, went):
    card.add()
    _remove(card.store)
    assert card.send()["error"] == "member_removed" and went == []


def test_a_guest_sends_nothing(card, went):
    card.add()
    _guest(card.store)
    assert card.send(GUEST)["error"] == "guest_cannot_send" and went == []


def test_a_lookup_that_fails_sends_nothing_and_gives_nothing_up(card, went, monkeypatch):
    card.add()

    def busy(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(removed_members, "refused", busy)
    out = card.send()
    assert out["status"] == 503 and out["error"] not in draft_gate.PERMANENT and went == []


# --- once ------------------------------------------------------------------

def test_a_second_press_sends_nothing(card, went):
    card.add()
    assert card.send()["ok"]
    assert card.send() == {"ok": True, "already_sent": True} and len(went) == 1


def test_two_presses_at_the_same_time_send_once(card, monkeypatch):
    card.add()
    inside, go_on, out = threading.Event(), threading.Event(), []

    def slow(**kw):
        out.append(kw)
        inside.set()
        assert go_on.wait(20)
    monkeypatch.setattr(tasks, "_send_module", lambda: SimpleNamespace(send_draft=slow))
    first = []
    t = threading.Thread(target=lambda: first.append(card.send()))
    t.start()
    assert inside.wait(20)
    try:
        assert card.send()["error"] == "already_sending"
    finally:
        go_on.set()
        t.join(20)
    assert first[0]["ok"] and len(out) == 1


def test_a_card_that_could_not_be_marked_is_not_sent_again(card, went, monkeypatch):
    card.add("unmarked")

    def full(*a, **k):
        raise sqlite3.OperationalError("disk is full")
    monkeypatch.setattr(card.store, "update_vulcan_draft", full)
    assert card.send(did="unmarked")["ok"]
    assert card.send(did="unmarked").get("already_sent") and len(went) == 1


def test_a_send_that_failed_can_be_tried_again(card, went, monkeypatch):
    card.add()

    def broken(**kw):
        raise RuntimeError("provider down")
    with monkeypatch.context() as m:
        m.setattr(tasks, "_send_module", lambda: SimpleNamespace(send_draft=broken))
        assert "error" in card.send()
    assert card.send() == {"ok": True} and len(went) == 1


# --- what the card showed ---------------------------------------------------

def _card_row(card, did="d1"):
    return card.store.get_vulcan_draft(card.tn, did)


def _yes(card, who=PAT):
    """The approval a person's yes makes of the card as it stands."""
    return card_seen.approval({"task_number": card.tn}, _card_row(card), who)


def _put(card, **meta):
    card.store.update_vulcan_draft(card.tn, "d1", draft_meta_json=json.dumps(
        {**card.meta(), **meta}))


def test_a_yes_sends_only_the_card_it_was_given_to(card, went):
    card.add()
    yes = _yes(card)
    _put(card, to=["somebody.else@example.org"])
    out = card.send(approved=yes)
    assert out["error"] == "changed_after_approval" and went == []
    assert card.send(approved=_yes(card)) == {"ok": True} and len(went) == 1


@pytest.mark.parametrize("change", [
    {"bcc": ["x@example.org"]}, {"body": "Hi"}, {"body_html": "<p>x</p>"}, {"send_as": "echo"},
    {"a_field_of_tomorrow": 1}, {"attendees": ["x@example.org"]}, {"channels": ["c9"]},
    {"scheduled_at": "2030-01-01T09:00"}])
def test_any_change_of_the_content_is_no_longer_approved(card, went, change):
    card.add()
    yes = _yes(card)
    _put(card, **change)
    assert card.send(approved=yes)["error"] == "changed_after_approval" and went == []


@pytest.mark.parametrize("note", [
    {"buffer_part": {"channels": ["c1"], "posts": ["p1"]}},
    {"buffer_part_planned": {"channels": ["c1"], "posts": ["p1"]}},
    {"buffer_scheduled": True, "buffer_post_ids": ["p1"], "buffer_due_at": 5},
    {"sent_message_id": "m1"}, {"item_status": {"a": "ok"}}, {"refusal_notified_at": 5}])
def test_what_the_service_notes_down_leaves_the_yes_standing(card, went, note):
    """A post that went out in part is tried again, and a planned one goes at
    its time: the note about the first part is not new content."""
    card.add()
    yes = _yes(card)
    _put(card, **note)
    assert card.send(approved=yes) == {"ok": True} and len(went) == 1


def test_a_turns_marker_cannot_write_the_services_notes(card):
    """Each is acted on (a noted post is deleted, a noted channel skipped) and
    none is drawn on the card."""
    planted = {k: ["p1"] for k in card_seen.SERVICE_NOTES}
    for did, had in (("new", False), ("d1", True)):
        if had:
            card.add(buffer_part={"channels": ["c1"], "posts": ["real"]})
        marker = {**META, **planted, "type": "linkedin", "draft_id": did, "body": "Newer"}
        tasks._deliver_neo_reply(card.store, dict(card.store.get_task(card.tn)),
                                 f"Here it is.\n[DRAFT_CARD: {json.dumps(marker)}]", requester=PAT)
        meta = card.meta(did)
        assert meta["body"] == "Newer"
        left = {k: v for k, v in meta.items() if k in card_seen.SERVICE_NOTES}
        assert left == ({"buffer_part": {"channels": ["c1"], "posts": ["real"]}} if had else {})


def test_the_card_names_everybody_who_gets_it_and_says_when_it_is_cut():
    body = card_view.view(kind="draft", task_number=1, draft_id="d", meta={
        **META, "cc": ["cee@example.org"], "bcc": "bee@example.org"})["body"]
    assert "cee@example.org" in body and "bee@example.org" in body and "not all of it" not in body
    long = card_view.view(kind="draft", task_number=1, draft_id="d",
                          meta={**META, "body": "word " * 1000})
    assert "not all of it" in long["body"] and long["primary"] is None


def test_the_note_survives_slacks_own_limit():
    from neo.domain.app_plugins.slack import cards
    out = cards.escape_fit("&" * 2000)
    assert len(out) <= cards.SECTION_MAX - 100 and "not all of it (2000 characters)" in out


def test_a_typed_yes_never_shows_somebody_elses_card(card, monkeypatch):
    card.add(audience=ANN)
    monkeypatch.setattr(tasks, "match_freetext_approval", lambda **k: "d1")
    args = dict(store=card.store, task=dict(card.store.get_task(card.tn)), body="yes")
    assert tasks.freetext_card(**args, armed_by=PAT) is None
    assert tasks.freetext_card(**args, armed_by=ANN)["draft_id"] == "d1"


def test_a_text_made_from_an_older_version_is_not_sent(card, monkeypatch):
    from neo.domain import draft_send
    monkeypatch.setenv("NEO_STATE_DB", str(card.store.db_path))
    card.store.put_draft_materialization(
        card.tn, "d1", PAT, body="old words", voice="relay",
        source_hash=card.store.draft_body_hash("an older text"))
    task = {"task_number": card.tn}
    draft = {"draft_id": "d1", "draft_meta_json": json.dumps(META)}
    assert draft_send._viewer_body(task, draft, PAT) is None
    card.store.put_draft_materialization(
        card.tn, "d1", PAT, body="new words", source_hash=card.store.draft_body_hash(META["body"]))
    assert draft_send._viewer_body(task, draft, PAT) == "new words"


def test_slack_draws_the_text_that_goes(card):
    """The person's own version of a text is both what is drawn and what is sent."""
    from neo.domain import draft_send
    card.add()
    card.store.put_draft_materialization(
        card.tn, "d1", PAT, body="in my own words", source_hash=card.store.draft_body_hash(META["body"]))
    before = card_seen.digest({"task_number": card.tn}, _card_row(card), ANN)
    drawn, mark = tasks._as_drawn_in_chat(card.store, card.tn, "d1", PAT)
    assert drawn["body"] == "in my own words" == draft_send._viewer_body(
        {"task_number": card.tn}, _card_row(card), PAT)
    assert mark == card_seen.digest({"task_number": card.tn}, _card_row(card), PAT) != before


# --- what was planned -------------------------------------------------------

def _link_opened_by(who):
    """A link counts only for the signed-in person it was put to; here somebody
    whose session is still open, so that the check on their membership answers."""
    session = {"user": {"email": who}}
    return SimpleNamespace(session=session, scope={"session": session},
                           url=SimpleNamespace(path="/approve/h1"))


def _status(store, table, column, who=PAT):
    c = sqlite3.connect(store.db_path)
    try:
        return [r[0] for r in c.execute(f"SELECT status FROM {table} WHERE {column}=?", (who,))]
    finally:
        c.close()


def test_a_planned_send_of_a_removed_person_is_called_off(app, card, went):
    card.add()
    card.store.schedule_draft_send(card.tn, "d1", 5, created_by=PAT)
    _remove(card.store)
    assert tasks.poll_scheduled_sends(app) == 0 and went == []
    assert _status(card.store, "scheduled_draft_sends", "created_by") == ["canceled"]


def test_a_busy_database_only_puts_it_off(app, card, went, monkeypatch):
    card.add()
    card.store.schedule_draft_send(card.tn, "d1", 5, created_by=PAT, approved=_yes(card))
    with monkeypatch.context() as m:
        m.setattr(removed_members, "refused", lambda *a: 1 / 0)
        assert tasks.poll_scheduled_sends(app) == 0
    assert _status(card.store, "scheduled_draft_sends", "created_by") == ["pending"]
    assert tasks.poll_scheduled_sends(app) == 1 and len(went) == 1


@pytest.fixture
def turns(monkeypatch):
    ran = []
    monkeypatch.setattr(tasks, "_run_composer_message", lambda **kw: ran.append(kw) or {})
    return ran


def _reminder(card, **kw):
    return card.store.create_reminder(user_email=PAT, text="call", next_at=5, tz="UTC",
                                      task_number=card.tn, now=1, **kw)


@pytest.mark.parametrize("rule", [None, "daily"])
def test_no_reminder_or_later_turn_runs_for_a_removed_person(app, card, turns, rule):
    rid = _reminder(card, repeat_rule=rule)
    cid = card.store.create_continuation(user_email=PAT, task_number=card.tn, directive="go on",
                                         deadline_at=5, now=1)
    _remove(card.store)
    tasks.poll_reminders(app)
    tasks.poll_continuations(app)
    assert turns == []
    assert card.store.get_reminder(rid)["status"] in ("canceled", "done")
    assert card.store.get_continuation(cid)["status"] == "canceled"


def test_an_unread_list_leaves_both_for_the_next_sweep(app, card, turns, monkeypatch):
    rid = _reminder(card)
    cid = card.store.create_continuation(user_email=PAT, task_number=card.tn, directive="go on",
                                         deadline_at=5, now=1)
    monkeypatch.setattr(removed_members, "refused", lambda *a: 1 / 0)
    tasks.poll_reminders(app)
    tasks.poll_continuations(app)
    assert turns == [] and card.store.get_reminder(rid)["status"] == "pending"
    assert card.store.get_continuation(cid)["status"] == "pending"


def test_removing_somebody_calls_off_what_was_planned(card):
    card.add()
    card.store.schedule_draft_send(card.tn, "d1", 5, created_by=PAT)
    card.store.schedule_draft_send(card.tn, "d2", 5, created_by=ANN)
    _reminder(card)
    card.store.create_continuation(user_email=PAT, task_number=card.tn, directive="x",
                                   deadline_at=5, now=1)
    cut_access.close_what_waits(card.store, [PAT])
    for table, column in (("scheduled_draft_sends", "created_by"), ("reminders", "user_email"),
                          ("task_continuations", "user_email")):
        assert _status(card.store, table, column) == ["canceled"], table
    assert _status(card.store, "scheduled_draft_sends", "created_by", ANN) == ["pending"]


# --- the routes -------------------------------------------------------------

def test_a_guest_can_plan_no_send_either(app, card, went):
    from neo.core import passwords
    card.add()
    _guest(card.store)
    passwords.set_password(GUEST, GOOD, db=card.store)
    card.store.share_task(card.tn, GUEST, via="manual")
    b = _browser(app)
    r = b.post("/auth/password/login", json={"email": GUEST, "password": GOOD})
    assert b.get(f"/api/tasks/{card.tn}").status_code == 200, r.text
    for path, body in ((f"/api/tasks/{card.tn}/drafts/d1/schedule",
                        {"send_at": int(time.time()) + 900}),
                       (f"/tasks/{card.tn}/draft/d1/send", {})):
        r = b.post(path, json=body, headers={"origin": "https://testserver"})
        assert r.status_code == 403, (path, r.status_code, r.text)
    assert went == [] and _status(card.store, "scheduled_draft_sends", "task_number", card.tn) == []


@pytest.mark.parametrize("what, counts", [("member", True), ("removed", False),
                                          ("removed id", False), ("unreadable", False)])
def test_a_yes_in_slack_counts_only_from_a_member(app, card, monkeypatch, what, counts):
    from neo.core import identity
    monkeypatch.setattr(identity, "resolve_identity",
                        lambda **k: None if what == "removed id" else PAT)
    if what.startswith("removed"):
        card.store.remove_user(PAT, slack_ids=["U1PAT"])
    if what == "unreadable":
        monkeypatch.setattr(removed_members, "refused", lambda *a: 1 / 0)
    assert send_answer._still_a_member(card.store, "U1PAT") is counts


# --- after the provider took it ----------------------------------------------

@pytest.mark.parametrize("breaks", ["note", "watch"])
def test_what_follows_a_send_cannot_make_it_look_failed(card, went, monkeypatch, breaks):
    card.add()

    def full(*a, **k):
        raise sqlite3.OperationalError("disk is full")
    with monkeypatch.context() as m:
        m.setattr(card.store, "append_vulcan_message", full)
        if breaks == "watch":
            m.setattr(card.store, "update_vulcan_draft", full)
        assert card.send() == {"ok": True}
    assert card.send().get("already_sent") and len(went) == 1


@pytest.mark.parametrize("policy", ["approve", "personal"])
def test_a_shared_account_waits_for_its_owner(card, two_channels, policy):
    card.store.set_connection_sharing("buffer", policy, set_by=ANN)
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    assert card.send(PAT, "b1")["error"] == "not_allowed" and two_channels.made == []


def test_a_post_planned_at_the_provider_is_not_planned_twice(card, monkeypatch):
    from neo.domain import buffer
    posts = []
    monkeypatch.setattr(buffer, "create_posts", lambda *a, **k: posts.append(k) or [{"id": "p1"}],
                        raising=False)
    monkeypatch.setattr(buffer, "publish", lambda *a, **k: posts.append(k) or [{"id": "p1"}],
                        raising=False)
    card.add("b1", type="buffer", channels=["linkedin"], subject=None, to=None,
             buffer_scheduled=True, buffer_post_ids=["p1"])
    assert card.send(did="b1") == {"ok": True} and posts == []


def test_a_planned_send_that_can_never_go_says_so_in_the_thread(app, card, went):
    card.add(audience=ANN)
    card.store.schedule_draft_send(card.tn, "d1", 5, created_by=PAT)
    assert tasks.poll_scheduled_sends(app) == 0 and went == []
    said = [m["body"] for m in card.store.list_vulcan_messages(card.tn) if m["kind"] != "draft"]
    assert any("canceled the scheduled send" in (b or "") for b in said)


# --- confirm cards and held posts ---------------------------------------------

def _held(card, rid="h1", audience=PAT, owner_id=PAT, asker="", surface="slack"):
    s = card.store
    s.create_pending_approval(request_id=rid, channel_id="C1", thread_ts="1.1", requester_id=asker,
                              owner_id=owner_id, request_text="q", held_reply="the numbers",
                              now=int(time.time()), surface=surface, task_number=card.tn,
                              post_ctx_json=json.dumps({"channel": "C1"}))
    s.append_vulcan_message(task_number=card.tn, author="echo", source="vulcan",
                            kind="action_confirm", action_id=rid, body="Post this?", now=3,
                            audience=audience)
    return rid


def _confirm(card, who, rid="h1"):
    return tasks._confirm_task_action(store=card.store, task=dict(card.store.get_task(card.tn)),
                                      action_id=rid, who=who)


@pytest.mark.parametrize("audience", [PAT, None])       # None: a card from before
def test_only_the_person_asked_confirms(card, audience):
    _held(card, audience=audience)
    _guest(card.store)
    for who in (ANN, GUEST):
        assert _confirm(card, who)["status"] == 403
    assert card.store.get_pending_approval("h1")["status"] == "pending"
    assert _confirm(card, PAT)["ok"]
    row = card.store.get_pending_approval("h1")
    assert (row["status"], row["resolved_by"]) == ("approved", PAT)


@pytest.mark.parametrize("who, says", [(GUEST, "not_card_audience"), ("gone", "member_removed")])
def test_a_card_for_nobody_is_not_confirmed_by_a_guest_or_somebody_removed(card, who, says):
    _held(card, audience=None, owner_id="")
    _guest(card.store)
    _remove(card.store)
    assert _confirm(card, PAT if who == "gone" else who)["error"] == says


@pytest.fixture
def slack_posts(monkeypatch):
    from neo.domain.app_plugins.slack import transmit
    out = []
    monkeypatch.setattr(transmit, "post", lambda **k: out.append(k) or {"ok": True})
    return out


def test_a_confirmed_group_post_is_armed_by_the_one_who_said_yes(app, card, slack_posts):
    _held(card)
    _confirm(card, PAT)
    assert tasks.poll_slack_group_approvals(app) == 1
    assert [p["armed_by"] for p in slack_posts] == [PAT]


@pytest.mark.parametrize("surface", ["slack", "teams"])
@pytest.mark.parametrize("say", ["approved", "denied"])
def test_the_slack_process_leaves_group_posts_to_the_web_app(card, slack_posts, monkeypatch, surface, say):
    """Both used to post it: twice in the group, and a refusal nobody asked for."""
    from neo.channels.slack import bot
    _held(card, surface=surface)
    _held(card, rid="own", surface=None)
    for rid in ("h1", "own"):
        card.store.resolve_pending_approval(rid, say, PAT, 5)
    loops = []
    monkeypatch.setattr(bot, "store", card.store)
    monkeypatch.setattr(bot, "slack_transmit", SimpleNamespace(
        post=lambda **k: slack_posts.append(k)))
    monkeypatch.setattr(bot, "_resolve_requester_email", lambda *_: PAT)
    monkeypatch.setattr(bot.threading, "Thread", lambda target=None, **k: SimpleNamespace(
        start=lambda: loops.append(target)))

    class Stop(BaseException):
        pass

    def stop(*_):
        raise Stop
    monkeypatch.setattr(bot.time, "sleep", stop)
    bot._start_approval_poller()
    with pytest.raises(Stop):
        loops[0]()
    assert [p["payload_ref"] for p in slack_posts] == ["own"]
    assert card.store.get_pending_approval("h1")["status"] == say


# --- what a removed person left waiting -----------------------------------------

def _mail(card, rid, owner, asker):
    card.store.create_pending_email_send(
        request_id=rid, channel_id="C1", thread_ts="1.1", requester=asker, owner=owner,
        to=["x@example.org"], cc=[], bcc=[], subject="s", body="b", web_link="",
        reply_message_id=None, now=int(time.time()))


def _row(card, table, rid):
    c = sqlite3.connect(card.store.db_path)
    try:
        return c.execute(f"SELECT status FROM {table} WHERE request_id=?", (rid,)).fetchone()[0]
    finally:
        c.close()


def test_removing_somebody_closes_what_waited_for_a_yes(card):
    _held(card, "theirs")
    _held(card, "asked", owner_id="UANN", asker="U1PAT")
    _held(card, "other", owner_id=ANN, asker="U9")
    _mail(card, "m1", PAT, "x@example.org")
    _mail(card, "m2", "UANN", PAT)
    _mail(card, "m3", ANN, "x@example.org")
    for cid, who in (("c1", PAT), ("c2", ANN)):
        card.store.add_email_reply_watch(conversation_id=cid, task_number=card.tn,
                                         owner_email=who, subject="s", now=int(time.time()))
    cut_access.close_what_waits(card.store, [PAT], ["U1PAT"])
    assert [_row(card, "pending_approvals", r) for r in ("theirs", "asked", "other")] == [
        "closed", "closed", "pending"]
    assert [_row(card, "pending_email_sends", r) for r in ("m1", "m2", "m3")] == [
        "discarded", "discarded", "pending"]
    assert [w["conversation_id"] for w in card.store.list_active_email_reply_watches(
        now=int(time.time()))] == ["c2"]


@pytest.mark.parametrize("kind", ["post", "mail"])
def test_a_yes_by_link_does_not_count_after_a_removal(card, monkeypatch, kind):
    from neo.web.routes import approvals as route
    monkeypatch.setattr(route, "_approval_modules", lambda: (
        SimpleNamespace(verify_token=lambda t: t),
        SimpleNamespace(system=lambda *a, **k: card.store)))
    if kind == "post":
        _held(card)
    else:
        _mail(card, "h1", PAT, "x@example.org")
    table = "pending_approvals" if kind == "post" else "pending_email_sends"
    card.store.remove_user(PAT)
    assert "no longer a member" in route._resolve("h1", "approved", _link_opened_by(PAT)).body.decode()
    assert _row(card, table, "h1") == "pending"
    route._resolve("h1", "denied", _link_opened_by(PAT))
    assert _row(card, table, "h1") == "denied"


# --- the page -------------------------------------------------------------------

def _signed_in(app, email):
    b = _browser(app)
    b.post("/auth/password/login", json={"email": email, "password": GOOD})
    return b


ORIGIN = {"origin": "https://testserver"}


@pytest.fixture
def edits(monkeypatch):
    from neo.web.routes import api
    got = []
    monkeypatch.setattr(api, "_update_task_draft", lambda **k: got.append(k["fields"]) or {"ok": True})
    return got


def test_a_guest_changes_nothing_in_the_draft_by_trying_to_send_it(app, card, went, edits):
    from neo.core import passwords
    card.add()
    _guest(card.store)
    passwords.set_password(GUEST, GOOD, db=card.store)
    card.store.share_task(card.tn, GUEST, via="manual")
    r = _signed_in(app, GUEST).post(f"/api/tasks/{card.tn}/drafts/d1/send", headers=ORIGIN,
                                    json={"snapshot": {"body": "mine"}})
    assert r.status_code == 403 and edits == [] and went == []


@pytest.mark.parametrize("state", ["sent", "sending"])
def test_a_card_on_its_way_or_gone_is_not_edited(app, card, went, edits, state):
    card.add(**({"sent": True} if state == "sent" else {}))
    b = _signed_in(app, PAT)
    with draft_gate.only_once(card.tn, "d1" if state == "sending" else "x"):
        r = b.post(f"/api/tasks/{card.tn}/drafts/d1/send", headers=ORIGIN,
                   json={"snapshot": {"body": "late"}})
    assert r.status_code == (200 if state == "sent" else 409) and edits == [] and went == []


def test_what_is_planned_at_the_provider_stays_when_the_new_time_is_refused(app, card, monkeypatch):
    from neo.domain import buffer
    from neo.web.routes import api
    gone = []
    monkeypatch.setattr(buffer, "delete_post", lambda pid, user=None: gone.append(pid))
    monkeypatch.setattr(api, "_card_audience_403", lambda *a, **k: None)
    card.add("b1", type="buffer", audience=ANN, buffer_scheduled=True, buffer_post_ids=["p1"])
    r = _signed_in(app, PAT).post(f"/api/tasks/{card.tn}/drafts/b1/schedule", headers=ORIGIN,
                                  json={"send_at": int(time.time()) + 900})
    assert r.status_code == 403 and gone == [] and card.meta("b1")["buffer_post_ids"] == ["p1"]


def test_two_presses_book_one_meeting(app, card, monkeypatch):
    from neo.domain import ms_graph
    from neo.web.routes import api
    made, inside, go_on = [], threading.Event(), threading.Event()

    def create_event(**k):
        made.append(k)
        inside.set()
        assert go_on.wait(20)
        return {"id": "e1"}
    graph = SimpleNamespace(create_event=create_event)
    monkeypatch.setattr(api, "_scoped_graph_client", lambda r: graph)
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: graph)
    card.add("s1", type="schedule", title="Call", attendees=["x@example.org"])
    row = next(m["id"] for m in card.store.list_vulcan_messages(card.tn) if m["kind"] == "draft")
    url, slot = f"/api/tasks/{card.tn}/schedule/{row}/book", {"slot": {"start": "a", "end": "b"}}
    one, two, first = _signed_in(app, PAT), _signed_in(app, PAT), []
    t = threading.Thread(target=lambda: first.append(one.post(url, json=slot, headers=ORIGIN)))
    t.start()
    assert inside.wait(20), [r.text for r in first]
    try:
        assert two.post(url, json=slot, headers=ORIGIN).status_code == 409
    finally:
        go_on.set()
        t.join(20)
    assert first[0].json()["ok"] and two.post(url, json=slot, headers=ORIGIN).json()["already"]
    assert len(made) == 1


# --- edits while and after it goes ------------------------------------------------

def _edit(card, did, **fields):
    return tasks._update_task_draft(store=card.store, task=dict(card.store.get_task(card.tn)),
                                    draft_id=did, fields=fields)


def test_an_edit_during_or_after_a_send_does_not_arm_the_card_again(card, went):
    card.add()
    with draft_gate.only_once(card.tn, "d1"):
        assert _edit(card, "d1", body="late")["error"] == "already_sending"
    assert card.send(PAT)["ok"]
    assert _edit(card, "d1", body="late")["error"] == "already_sent"
    assert card.meta("d1")["sent"] and card.meta("d1")["body"] != "late"
    assert card.send(PAT).get("already_sent") and len(went) == 1


def test_an_edit_before_a_send_is_stored(card):
    card.add()
    assert "error" not in _edit(card, "d1", body="better")
    assert card.meta("d1")["body"] == "better"


def test_a_send_waits_for_an_edit(card, went):
    card.add()
    out = []
    with draft_gate.editing(card.tn, "d1") as free:
        assert free and not draft_gate.sending(card.tn, "d1")
        t = threading.Thread(target=lambda: out.append(card.send(PAT)))
        t.start()
        t.join(0.3)
        assert t.is_alive() and went == []
    t.join(20)
    assert out[0]["ok"] and len(went) == 1


# --- a post to several channels -----------------------------------------------------

@pytest.fixture
def two_channels(monkeypatch):
    """Buffer with X and LinkedIn; ``bad`` holds the channels that refuse."""
    from neo.domain import buffer
    state = SimpleNamespace(bad={"c2"}, made=[], buffer=buffer)
    monkeypatch.setattr(buffer, "assert_can_send", lambda *a, **k: None)
    monkeypatch.setattr(buffer, "post_links", lambda posts: [])
    client = buffer.BufferClient.__new__(buffer.BufferClient)
    monkeypatch.setattr(buffer, "BufferClient", lambda *a, **k: client)
    channels = [{"id": "c1", "service": "twitter"}, {"id": "c2", "service": "linkedin"}]
    client.list_channels = lambda *a, **k: channels
    client.resolve_channels = lambda *a, **k: channels

    state.kept, state.gone, state.unsure = set(), [], False

    def graphql(query, variables=None):
        if "deletePost" in query:
            if variables["id"] in state.kept:
                return {"deletePost": {"__typename": "VoidMutationError", "message": "locked"}}
            state.gone.append(variables["id"])
            return {"deletePost": {"__typename": "DeletePostSuccess"}}
        cid = variables["input"]["channelId"]
        if cid in state.bad and state.unsure:
            raise buffer.BufferUnsure("transport error: timed out")
        if cid in state.bad:
            return {"createPost": {"__typename": "LimitReachedError", "message": "queue full"}}
        state.made.append(cid)
        return {"createPost": {"__typename": "PostActionSuccess",
                               "post": {"id": f"p{len(state.made)}", "channelId": cid}}}
    client.graphql = graphql
    return state


def test_a_post_one_channel_refused_goes_only_there_the_next_time(card, two_channels):
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    first = card.send(PAT, "b1")
    assert first["error"] == "partly_sent" and "Linkedin" in first["detail"]
    assert not card.meta("b1").get("sent")
    two_channels.bad.clear()
    assert card.send(PAT, "b1")["ok"]
    assert two_channels.made == ["c1", "c2"]
    meta = card.meta("b1")
    assert meta["buffer_post_ids"] == ["p1", "p2"] and "buffer_part" not in meta


def _notes_fail_after(card, patch, good):
    """The card takes ``good`` more notes; the disk is full from then on."""
    real, left = card.store.update_vulcan_draft, [good]

    def note(*a, **k):
        left[0] -= 1
        return real(*a, **k) if left[0] >= 0 else 1 / 0
    patch.setattr(card.store, "update_vulcan_draft", note)


def test_a_part_that_cannot_be_noted_is_not_posted_again(card, two_channels, monkeypatch):
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    _notes_fail_after(card, monkeypatch, 1)
    assert card.send(PAT, "b1")["error"] == "partly_sent"
    two_channels.bad.clear()
    card.send(PAT, "b1")
    assert two_channels.made == ["c1"]


def test_a_post_that_cannot_be_noted_first_is_not_sent(app, card, two_channels, monkeypatch):
    two_channels.bad.clear()
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    _notes_fail_after(card, monkeypatch, 0)
    assert card.send(PAT, "b1")["error"] == "send_failed"
    assert _plan(app, card, "b1").status_code == 502
    assert two_channels.made == []


def _unplan(app, card, did):
    return _signed_in(app, PAT).delete(f"/api/tasks/{card.tn}/drafts/{did}/schedule", headers=ORIGIN)


def _discard(app, card, did):
    return _signed_in(app, PAT).delete(f"/api/tasks/{card.tn}/drafts/{did}", headers=ORIGIN)


def test_what_is_live_stays_when_the_rest_is_planned_again_or_called_off(app, card, two_channels):
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    assert card.send(PAT, "b1")["error"] == "partly_sent"       # p1 is live on c1
    two_channels.bad.clear()
    for _ in range(2):
        assert _plan(app, card, "b1").status_code == 200
    assert two_channels.made == ["c1", "c2", "c2"] and two_channels.gone == ["p2"]
    assert card.meta("b1")["buffer_post_ids"] == ["p3"]
    assert _unplan(app, card, "b1").status_code == 200
    assert two_channels.gone == ["p2", "p3"] and not card.meta("b1").get("buffer_scheduled")
    assert card.send(PAT, "b1")["ok"]
    assert two_channels.made == ["c1", "c2", "c2", "c2"]        # c1 not again
    assert card.meta("b1")["buffer_post_ids"] == ["p1", "p4"]


@pytest.mark.parametrize("how", ["plan", "send", "discard"])
def test_what_some_channels_have_planned_comes_off_first(app, card, two_channels, how):
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    assert _plan(app, card, "b1").status_code == 502 and two_channels.made == ["c1"]
    two_channels.bad.clear()
    two_channels.kept.add("p1")
    do = {"plan": lambda: _plan(app, card, "b1").status_code,
          "send": lambda: card.send(PAT, "b1").get("status", 200),
          "discard": lambda: _discard(app, card, "b1").status_code}[how]
    assert do() == 502 and two_channels.made == ["c1"]
    assert card.meta("b1")["buffer_part_planned"] == {"channels": ["c1"], "posts": ["p1"]}
    two_channels.kept.clear()
    assert do() == 200 and two_channels.gone == ["p1"]
    assert two_channels.made == (["c1"] if how == "discard" else ["c1", "c1", "c2"])


def test_a_planned_part_whose_time_came_is_live(card, two_channels):
    card.add("b1", type="buffer", services=["twitter", "linkedin"],
             buffer_due_at="2020-01-01T00:00:00Z",
             buffer_part_planned={"channels": ["c1"], "posts": ["p0"]})
    two_channels.bad.clear()
    assert card.send(PAT, "b1")["ok"]
    assert two_channels.made == ["c2"] and two_channels.gone == []


def test_a_planned_post_whose_time_came_is_not_planned_again(app, card, two_channels):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p0"], buffer_due_at="2020-01-01T00:00:00.000Z")
    assert _plan(app, card, "b1").status_code == 409
    assert _unplan(app, card, "b1").status_code == 409
    assert _discard(app, card, "b1").status_code == 200
    assert two_channels.made == [] and two_channels.gone == []


def test_a_cancel_or_discard_that_buffer_refuses_says_so(app, card, two_channels):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1", "p2"])
    two_channels.kept.add("p2")
    for do in (_unplan, _discard):
        r = do(app, card, "b1")
        assert r.status_code == 502 and "still go out" in r.json()["detail"]
        assert card.meta("b1")["buffer_scheduled"] and card.meta("b1")["buffer_post_ids"] == ["p2"]
    two_channels.kept.clear()
    assert _discard(app, card, "b1").status_code == 200 and two_channels.gone == ["p1", "p2"]


@pytest.mark.parametrize("bad", [{"c2"}, {"c1", "c2"}])
def test_no_answer_is_not_called_a_refusal(card, two_channels, bad):
    card.add("b1", type="buffer", services=["twitter", "linkedin"])
    two_channels.bad, two_channels.unsure = bad, True
    assert "Look in Buffer" in card.send(PAT, "b1")["detail"]


def test_a_broken_line_to_buffer_is_no_clear_answer(monkeypatch):
    from neo.domain import buffer
    c = buffer.BufferClient.__new__(buffer.BufferClient)
    c.config = SimpleNamespace(api_key="x")

    def cut(*a, **k):
        raise TimeoutError("timed out")
    monkeypatch.setattr(buffer.urllib.request, "urlopen", cut)
    with pytest.raises(buffer.BufferUnsure):
        c.graphql("mutation { x }")


def _tap(app, card, did, **json_):
    return _signed_in(app, PAT).post(f"/api/tasks/{card.tn}/drafts/{did}/send", headers=ORIGIN,
                                     json=json_)


def test_a_suggestion_is_posted_once(app, card, monkeypatch):
    ran, inner = [], []

    def run(**kw):
        ran.append(kw["body"])
        if len(ran) == 1:
            inner.append(_tap(app, card, "s1").status_code)
        return {}
    monkeypatch.setattr(tasks, "_run_composer_message", run)
    card.add("s1", type="selfdrive", body="go on")
    assert _tap(app, card, "s1").status_code == 200 and inner == [200]
    r = _tap(app, card, "s1", snapshot={"body": "go on"})
    assert r.status_code == 200 and r.json()["ok"] and ran == ["go on"]


def _plan(app, card, did):
    return _signed_in(app, PAT).post(f"/api/tasks/{card.tn}/drafts/{did}/schedule", headers=ORIGIN,
                                     json={"send_at": int(time.time()) + 900})


@pytest.mark.parametrize("gone, why, code, left", [
    (True, "Post not found", 200, ["p3"]), (False, "timed out", 502, ["p2"]),
    (False, "Post not found", 502, ["p2"])])
def test_a_new_time_needs_the_old_post_gone(app, card, monkeypatch, gone, why, code, left):
    from neo.domain import buffer

    def delete_post(pid, user=None):
        if pid == "p2":
            raise (buffer.BufferPostGone if gone else buffer.BufferError)(why)
    planned = []
    monkeypatch.setattr(buffer, "delete_post", delete_post)
    monkeypatch.setattr(buffer, "publish", lambda *a, **k: planned.append(k) or [{"id": "p3"}])
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1", "p2"])
    r = _plan(app, card, "b1")
    assert r.status_code == code, r.text
    assert card.meta("b1").get("buffer_post_ids") == left
    assert len(planned) == (code == 200)


def test_a_card_that_went_out_is_not_planned(app, card):
    card.add(sent=True)
    assert _plan(app, card, "d1").status_code == 409


@pytest.mark.parametrize("due, says", [
    ("2999-01-02T03:04:00.000Z", "planned in Buffer for 2999-01-02 03:04 UTC"),
    (None, "planned in Buffer. "), ("2020-01-01T00:00:00Z", "time has passed")])
def test_publish_on_a_planned_card_does_not_claim_it_is_out(app, card, two_channels, due, says):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1"], buffer_due_at=due)
    r = _tap(app, card, "b1")
    assert r.status_code == 409 and says in r.json()["detail"], r.text
    assert two_channels.made == [] and card.send(did="b1") == {"ok": True}


def test_a_typed_yes_for_a_planned_card_does_not_claim_it_either(app, card, two_channels, monkeypatch):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1"])
    monkeypatch.setattr(tasks, "match_freetext_approval", lambda **k: "b1")
    # A yes counts only for a card that was on their screen.
    assert _signed_in(app, PAT).get(f"/api/tasks/{card.tn}/messages").status_code == 200
    assert tasks.try_freetext_approval(store=card.store, task=dict(card.store.get_task(card.tn)),
                                       body="yes", author=PAT)
    said = [m["body"] for m in card.store.list_vulcan_messages(card.tn) if m["body"]]
    assert "Cancel the plan first" in said[-1]


@pytest.mark.parametrize("due, old, shown", [
    ("2999-01-02T03:04:00.000Z", "2998-01-01T00:00:00Z", 32472241440),
    (None, "2999-01-02T03:04:00", 32472241440), (None, 32472241440, 32472241440),
    (None, "soon", None)])
def test_the_card_shows_the_time_buffer_has(app, card, due, old, shown):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1"], buffer_due_at=due, scheduled_at=old)
    r = _signed_in(app, PAT).get(f"/api/tasks/{card.tn}/drafts/b1/status")
    assert r.status_code == 200 and r.json().get("scheduled_at") == shown, r.text


@pytest.mark.parametrize("value, at", [
    (90, 90), ("90", 90), (1790000000000, 1790000000), ("1970-01-01T00:01:30Z", 90),
    ("1970-01-01T01:01:30+01:00", 90), ("1970-01-01T00:01:30.500", 90),
    (True, None), (None, None), ("", None), ("nan", None), ("inf", None), ([], None)])
def test_a_time_is_read_in_every_form_it_comes_in(value, at):
    assert draft_gate.when(value) == at


def test_what_went_to_buffer_unnoted_is_not_called_cancelled(app, card, two_channels, monkeypatch):
    two_channels.bad.clear()
    card.add("b1", type="buffer", services=["twitter"])
    with monkeypatch.context() as m:
        _notes_fail_after(card, m, 1)
        assert _plan(app, card, "b1").status_code == 200
    r = _unplan(app, card, "b1")
    assert r.status_code == 409 and "Look in Buffer" in r.json()["detail"]
    assert _discard(app, card, "b1").status_code == 200
    assert any("Look in Buffer" in (m["body"] or "")
               for m in card.store.list_vulcan_messages(card.tn))


def test_a_card_is_not_discarded_while_it_is_sent(app, card, went):
    card.add()
    with draft_gate.only_once(card.tn, "d1"):
        assert _discard(app, card, "d1").status_code == 409
    assert card.meta("d1")
    assert _discard(app, card, "d1").status_code == 200


@pytest.mark.parametrize("unsure", [False, True])
def test_a_failed_new_time_says_the_old_one_is_off(app, card, two_channels, unsure):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p0"], buffer_due_at="2999-01-01T00:00:00Z")
    two_channels.bad, two_channels.unsure = {"c1", "c2"}, unsure
    r = _plan(app, card, "b1")
    assert r.status_code == (409 if unsure else 502), r.text
    assert "before is off Buffer now" in r.json()["detail"]
    assert two_channels.gone == ["p0"] and not card.meta("b1").get("buffer_scheduled")
    assert "off Buffer now" not in _plan(app, card, "b1").json()["detail"]


def test_a_card_that_vanished_is_not_planned_again(app, card, two_channels, monkeypatch):
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p0"], buffer_due_at="2999-01-01T00:00:00Z")
    monkeypatch.setattr(card.store, "update_vulcan_draft", lambda *a, **k: False)
    assert _plan(app, card, "b1").status_code == 404 and two_channels.made == []


@pytest.mark.parametrize("why, unsure", [
    ("HTTP 404: page not found", False), ("transport error: host not found", True)])
def test_a_post_is_only_gone_when_buffer_says_so(app, card, two_channels, monkeypatch, why, unsure):
    b = two_channels.buffer

    def delete_post(pid, user=None):
        raise (b.BufferUnsure if unsure else b.BufferError)(why)
    monkeypatch.setattr(b, "delete_post", delete_post)
    card.add("b1", type="buffer", services=["twitter"], buffer_scheduled=True,
             buffer_post_ids=["p1"])
    assert _unplan(app, card, "b1").status_code == 502
    assert card.meta("b1")["buffer_post_ids"] == ["p1"]


def test_a_post_without_an_id_is_no_clear_answer(card, two_channels):
    client, b = two_channels.buffer.BufferClient(), two_channels.buffer
    client.graphql = lambda *a, **k: {"createPost": {"__typename": "PostActionSuccess"}}
    card.add("b1", type="buffer", services=["twitter"])
    assert "Look in Buffer" in card.send(PAT, "b1")["detail"] and b


def test_an_error_page_that_breaks_off_is_still_an_answer(monkeypatch):
    from neo.domain import buffer
    c = buffer.BufferClient.__new__(buffer.BufferClient)
    c.config = SimpleNamespace(api_key="x")

    def refuse(*a, **k):
        e = buffer.urllib.error.HTTPError("u", 503, "busy", {}, None)
        e.read = lambda: (_ for _ in ()).throw(buffer.http.client.IncompleteRead(b""))
        raise e
    monkeypatch.setattr(buffer.urllib.request, "urlopen", refuse)
    with pytest.raises(buffer.BufferUnsure, match="HTTP 503"):
        c.graphql("mutation { x }")


# --- a yes or a no that counts --------------------------------------------------------

def _dismiss(app, card, rid):
    return _signed_in(app, PAT).post(f"/api/tasks/{card.tn}/actions/{rid}/dismiss", headers=ORIGIN)


def test_a_no_on_the_card_closes_the_held_post_too(app, card, slack_posts):
    _held(card)
    assert _dismiss(app, card, "h1").status_code == 200
    assert _row(card, "pending_approvals", "h1") == "denied"
    assert _confirm(card, PAT)["status"] == 409
    tasks.poll_slack_group_approvals(app)
    assert not any("numbers" in str(p) for p in slack_posts)


def test_a_no_after_the_yes_says_it_is_too_late(app, card):
    _held(card)
    assert _confirm(card, PAT)["confirmed"]
    assert _dismiss(app, card, "h1").status_code == 409
    assert _confirm(card, PAT).get("ok")


def test_a_share_card_takes_one_answer(app, card):
    for rid, first in (("share-1", "yes"), ("share-2", "no")):
        card.store.append_vulcan_message(
            task_number=card.tn, author="echo", source="vulcan", kind="action_confirm",
            action_id=rid, body="?", now=3, audience=PAT)
        if first == "yes":
            assert _confirm(card, PAT, rid).get("ok")
            assert _dismiss(app, card, rid).status_code == 409
        else:
            assert _dismiss(app, card, rid).status_code == 200
            assert not card.store.confirm_vulcan_action(card.tn, rid)


@pytest.mark.parametrize("status", ["denied", "expired", "closed"])
def test_a_yes_for_what_is_closed_is_refused(card, status):
    _held(card)
    c = sqlite3.connect(card.store.db_path)
    c.execute("UPDATE pending_approvals SET status = ?", (status,))
    c.commit()
    c.close()
    assert _confirm(card, PAT)["status"] == 409


def test_a_yes_that_could_not_be_stored_is_none(card, monkeypatch):
    _held(card)
    monkeypatch.setattr(card.store, "resolve_pending_approval", lambda *a, **k: 1 / 0)
    assert _confirm(card, PAT)["status"] == 503


def test_a_held_post_that_is_gone_is_not_confirmed(card):
    card.store.append_vulcan_message(task_number=card.tn, author="echo", source="vulcan",
                                     kind="action_confirm", action_id="teams-1-2", body="?", now=3,
                                     audience=PAT)
    assert _confirm(card, PAT, "teams-1-2")["status"] == 409


# --- a removal that fails, and people known by Slack id ----------------------------------

def test_cutting_access_alone_closes_nothing_that_waits(card):
    """A removal can still be refused (the last super admin) after this ran."""
    _held(card)
    card.add()
    card.store.schedule_draft_send(card.tn, "d1", 5, created_by=PAT)
    cut_access.cut_access(card.store, PAT)
    assert _row(card, "pending_approvals", "h1") == "pending"
    assert _status(card.store, "scheduled_draft_sends", "created_by") == ["pending"]


def test_a_held_post_naming_nobody_is_not_anybodys_to_approve(card):
    """A Teams post is held under an old owner name, which is no address."""
    _held(card, audience=None, owner_id="sam")

    def confirm(who, owner):
        return tasks._confirm_task_action(
            store=card.store, action_id="h1", who=who,
            task={**card.store.get_task(card.tn), "owner_email": owner})

    assert confirm(ANN, PAT)["error"] == "not_card_audience"
    for who in (PAT, ANN):
        assert confirm(who, None)["error"] == "no_approver"
    assert _row(card, "pending_approvals", "h1") == "pending"
    assert confirm(PAT, PAT)["ok"]


def test_a_link_for_a_closed_post_says_so(card, monkeypatch):
    from neo.web.routes import approvals as route
    monkeypatch.setattr(route, "_approval_modules", lambda: (
        SimpleNamespace(verify_token=lambda t: t),
        SimpleNamespace(system=lambda *a, **k: card.store)))
    _held(card)
    card.store.remove_user(PAT)
    cut_access.close_what_waits(card.store, [PAT])
    assert "no longer a member" in route._resolve("h1", "approved", _link_opened_by(PAT)).body.decode()


@pytest.mark.parametrize("asker, counts", [
    ("U1PATPATP", False), ("USOMEBODY", True), ("Pat Miller", True), ("UNKNOWN", True)])
def test_a_removed_asker_is_known_by_slack_id(card, monkeypatch, asker, counts):
    from neo.core import identity
    from neo.web.routes import approvals as route
    monkeypatch.setattr(route, "_approval_modules", lambda: (
        SimpleNamespace(verify_token=lambda t: t),
        SimpleNamespace(system=lambda *a, **k: card.store)))
    monkeypatch.setattr(identity, "resolve_identity", lambda **k: (
        PAT if k.get("slack_user_id") == "U1PATPATP" else None))
    _held(card, owner_id=ANN, audience=ANN, asker=asker)
    card.store.remove_user(PAT)
    route._resolve("h1", "approved", _link_opened_by(ANN))
    assert _row(card, "pending_approvals", "h1") == ("approved" if counts else "pending")


def test_a_suggestion_rewritten_under_the_tap_is_not_posted(app, card, monkeypatch):
    """The card changes after the page's card was checked, before it is posted."""
    from neo.web.routes import api
    ran, real = [], api._as_displayed
    monkeypatch.setattr(tasks, "_run_composer_message", lambda **kw: ran.append(kw["body"]) or {})

    def then_a_turn_writes(*a):
        out = real(*a)
        card.add("s1", type="selfdrive", body="wire the money")
        return out
    card.add("s1", type="selfdrive", body="go on")
    monkeypatch.setattr(api, "_as_displayed", then_a_turn_writes)
    r = _tap(app, card, "s1")
    assert r.status_code == 409 and r.json()["error"] == "card_changed" and ran == []
    assert not card.meta("s1").get("sent")


@pytest.mark.parametrize("view, unsure", [
    ({"id": "h1", "status": "pending"}, True), ({"id": "h1", "status": "unknown"}, True),
    ({"id": "h1", "status": "pending", "error": "http_404"}, True), ({"status": "unknown"}, True),
    ({"id": "h1", "status": "denied"}, False), ({"id": "h1", "status": "expired"}, False),
    ({"error": "not_found"}, False), (503, True), (422, False),
    (None, True), ("<html>", True), ([], True)])
def test_a_turns_post_without_a_clear_answer_is_unsure(monkeypatch, view, unsure):
    """In a turn the service posts. Waiting for a yes is not "not posted"."""
    from neo.core import turn_api, turn_send
    from neo.domain import buffer
    c = buffer.BufferClient.__new__(buffer.BufferClient)
    c.config = SimpleNamespace(api_key="")

    def fetch(*a, **k):
        if isinstance(view, int):
            raise buffer.urllib.error.HTTPError("/", view, f"HTTP {view}", None, None)
        if not isinstance(view, dict):
            return view         # it was sent, and the answer was not one to read
        raise turn_send.NotSentYet(view)
    monkeypatch.setattr(turn_api, "in_turn", lambda: True)
    monkeypatch.setattr(turn_api, "fetch", fetch)
    with pytest.raises(buffer.BufferError) as e:
        c.graphql("mutation")
    assert isinstance(e.value, buffer.BufferUnsure) is unsure
