"""What a card shows is what its Send does: mail, invitations and texts.

Throwaway database; every provider is a stand-in.
"""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from neo.core import card_view, connections
from neo.domain import draft_send, imessages
from neo.web.routes import tasks
from neo.web.tests.test_removed_member_stays_out import ANN, GOOD, PAT, _browser
from neo.web.tests.test_what_was_approved_goes_out import (  # noqa: F401 — fixtures
    MAIL, app, card, outlook)

HERE = Path(__file__).parent
TRICK = '"x@corp.example@" <other@outside.example>'


def _cases(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))["cases"]


# --- mail: the address on the card is the address it goes to ---------------------------

@pytest.mark.parametrize("c", _cases("mail_address_cases.json"), ids=lambda c: repr(c["in"])[:40])
def test_a_recipient_field_is_read_one_way(c):
    people = card_view.mail_people(c["in"])
    assert [p["address"] for p in people] == c["out"]
    assert all(p["address"] or p["raw"] for p in people)   # nobody vanishes


@pytest.mark.parametrize("field", ["to", "cc", "bcc"])
@pytest.mark.parametrize("draft_id,voice", [
    ("AAMkReal", "user"), ("draft-1", "user"), ("draft-1", "echo")])
def test_an_address_that_reads_two_ways_is_never_mailed(outlook, monkeypatch, field, draft_id, voice):
    from neo.domain import email_app
    monkeypatch.setattr(email_app, "AppOnlyGraphClient",
                        lambda *a, **k: pytest.fail("reached the mailbox"))
    with pytest.raises(draft_send.DraftSendError, match="outside.example") as e:
        draft_send._send_email_reply(
            {**MAIL, "draft_id": draft_id, "send_as": voice, field: [TRICK]})
    assert e.value.refused and outlook.sent == [] and outlook.patched == []


def test_an_address_that_reads_two_ways_is_never_mailed_from_google(monkeypatch):
    monkeypatch.setattr(draft_send, "_gmail_client", lambda *a: pytest.fail("reached Gmail"))
    with pytest.raises(draft_send.DraftSendError, match="outside.example"):
        draft_send._send_email_reply({**MAIL, "send_via": "google", "to": TRICK})


def test_ordinary_mail_from_google_goes_to_the_addresses_on_the_card(monkeypatch):
    import base64
    from email import message_from_bytes
    sent = []
    call = SimpleNamespace(send=lambda userId, body: sent.append(body) or SimpleNamespace(
        execute=lambda: {}))
    monkeypatch.setattr(draft_send, "_gmail_client", lambda *a: SimpleNamespace(
        users=lambda: SimpleNamespace(messages=lambda: call)))
    monkeypatch.setattr(draft_send, "_gmail_account_email", lambda m: PAT)
    monkeypatch.setattr(draft_send, "_user_footer", lambda m: "")
    draft_send._send_email_reply({
        **MAIL, "draft_id": "draft-1", "send_via": "google",
        "to": '"Doe, Jane" <jane@example.org>', "cc": [{"name": "Lee", "email": "lee@example.org"}]})
    mail = message_from_bytes(base64.urlsafe_b64decode(sent[0]["raw"]))
    assert (mail["To"], mail["Cc"]) == ("jane@example.org", "lee@example.org")


def test_an_ordinary_new_mail_goes_to_the_addresses_on_the_card(monkeypatch):
    from neo.domain import ms_graph
    sent = []
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: SimpleNamespace(
        send_mail=lambda **kw: sent.append(kw)))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda m: None)
    monkeypatch.setattr(draft_send, "_user_footer", lambda m: "")
    draft_send._send_email_reply({**MAIL, "draft_id": "draft-1",
                                  "to": "Doe, Jane <jane@example.org>; bo@example.org", "cc": None})
    assert (sent[0]["to"], sent[0]["cc"]) == (["jane@example.org", "bo@example.org"], [])


def _put(card, meta, draft_id="d1"):
    card.store.append_vulcan_message(
        task_number=card.tn, author="echo", source="vulcan", kind="draft", draft_id=draft_id,
        now=2, draft_meta_json=json.dumps({**meta, "draft_id": draft_id}))


def _shown(card, viewer=PAT, draft_id="d1"):
    row = card.store.get_vulcan_draft(card.tn, draft_id)
    return tasks._project_message(dict(row), viewer_email=viewer, store=card.store)["draft_meta"]


def test_saving_a_card_refuses_a_new_unreadable_address_and_lets_an_old_one_go(card, monkeypatch):
    pushed = []
    monkeypatch.setattr(tasks, "_provider_update_draft", lambda **k: pushed.append(k["fields"]))
    _put(card, {**MAIL, "to": [TRICK, "jordan@example.org"]})
    task = dict(card.store.get_task(card.tn))
    save = lambda **f: tasks._update_task_draft(  # noqa: E731
        store=card.store, task=task, draft_id="d1", fields=f)
    no = save(cc=[TRICK.replace("other", "second")])
    assert no.get("status") == 400 and "second@outside.example" in no["detail"] and pushed == []
    yes = save(to=["jordan@example.org"])
    assert yes["draft"]["to"] == ["jordan@example.org"] and pushed[-1]["to"] == ["jordan@example.org"]


def test_a_saved_card_comes_back_with_whole_addresses(card, monkeypatch):
    monkeypatch.setattr(tasks, "_provider_update_draft", lambda **k: None)
    _put(card, {**MAIL, "to": '"Doe, Jane" <jane@example.org>'})
    out = tasks._update_task_draft(store=card.store, task=dict(card.store.get_task(card.tn)),
                                   draft_id="d1", fields={"subject": "New"})
    assert out["draft"]["to"] == ["jane@example.org"]


def test_a_gmail_header_with_a_comma_in_a_name_is_one_person():
    snap = tasks._provider_sent_snapshot(gmail_draft={
        "headers": {"To": '"Doe, Jane" <jane@example.org>, bo@example.org'}, "text": "Hi"})
    assert snap["to"] == ["jane@example.org", "bo@example.org"]


def test_a_chat_message_names_the_address_not_the_quoted_name():
    said = card_view._addressed_text(
        {"type": "email", "to": [{"name": "Sam", "email": "sam@example.org"}, "Lee <lee@example.org>"],
         "body": "Hi"}, card_view.PLAIN)
    assert "sam@example.org, lee@example.org" in said


# --- an invitation --------------------------------------------------------------------------

@pytest.fixture
def calendar(monkeypatch):
    from neo.domain import ms_graph
    made = []
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: SimpleNamespace(
        create_event=lambda **kw: made.append(kw)))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda m: None)
    return made


EVENT = {"type": "calendar", "title": "Kickoff", "attendees": ["sam@example.org"],
         "date": "2027-02-03", "time": "2 PM ET"}


@pytest.mark.parametrize("c", _cases("event_card_cases.json"), ids=lambda c: repr(c["in"])[:60])
def test_an_invitation_is_read_one_way(c, calendar):
    facts = card_view.event_facts(c["in"], draft_send.VIDEO_KINDS)
    want = c["out"]
    assert {**facts, "attendees": [p["address"] for p in facts["attendees"]],
            "problem": bool(facts["problem"])} == want
    meta = {**c["in"], "date": "2027-02-03", "time": "9 AM"}
    if want["problem"]:
        with pytest.raises(draft_send.DraftSendError):
            draft_send._send_calendar(meta)
        assert calendar == []
    elif want["video"] != "meet":
        draft_send._send_calendar(meta)
        got = calendar[0]
        assert got["attendees"] == want["attendees"] and got["subject"] == want["title"]
        assert (got["body"] or "") == want["text"] and got["is_online_meeting"] == (want["video"] == "teams")
        assert got["start"] == "2027-02-03T09:00:00"
        assert got["end"] == f"2027-02-03T{9 + want['minutes'] // 60:02d}:{want['minutes'] % 60:02d}:00"


@pytest.mark.parametrize("kind", ["calendar", "event", "meeting", "invite"])
def test_an_ordinary_invitation_goes_out(calendar, monkeypatch, kind):
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")      # the calendar is a stand-in
    draft_send.send_draft(task={}, draft={"draft_id": "cal-1", "draft_meta_json": json.dumps({
        **EVENT, "type": kind, "body": "Line one\nLine <two>", "duration_min": 30})})
    assert calendar[0]["attendees"] == ["sam@example.org"]
    assert calendar[0]["end"] == "2027-02-03T14:30:00"
    # the words on the card arrive as words, not as markup
    assert calendar[0]["body"] == "Line one<br>Line &lt;two&gt;"


# --- a text ---------------------------------------------------------------------------------

SAM, EVE = "+14155550101", "+14155550199"


@pytest.fixture
def texts(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")      # only fills the throwaway outbox
    monkeypatch.setattr(imessages, "DB_PATH", tmp_path / "imessages.db")
    monkeypatch.setattr(connections, "_primary", lambda: PAT)   # whose phone it is
    c = imessages._conn()
    now = int(time.time())
    for n, (guid, who, name, group) in enumerate([
            (f"iMessage;-;{EVE}", EVE, "", 0), (f"iMessage;-;{SAM}", SAM, "", 0),
            ("iMessage;+;chat77", SAM, "Climbing", 1), ("iMessage;+;chat77", EVE, "Climbing", 1),
            ("iMessage;+;chat88", EVE, "", 1)]):
        c.execute("INSERT INTO messages (guid, chat_guid, chat_identifier, chat_name, handle,"
                  " is_group, body, sent_at) VALUES (?,?,?,?,?,?,?,?)",
                  (f"g{n}", guid, guid.split(";")[-1], name, who, group, "hi", now))
    c.execute("INSERT INTO contacts (owner, handle, name) VALUES (?,?,?)", (PAT, SAM, "Sam Member"))
    c.execute("INSERT INTO contacts (owner, handle, name) VALUES (?,?,?)", (PAT, EVE, "Eve Other"))
    c.commit()
    c.close()
    return lambda: [dict(r) for r in imessages._conn().execute("SELECT * FROM outbox")]


@pytest.mark.parametrize("meta,shows,hides", [
    ({"to": "Sam Member", "chat_guid": f"iMessage;-;{EVE}"}, [EVE, "Eve Other"], []),
    ({"to": "Sam Member", "handle": SAM, "chat_guid": f"iMessage;-;{EVE}"}, [EVE], [SAM]),
    ({"to": "Sam Member", "handle": EVE}, [EVE, "Eve Other"], []),
    ({"to": "Just Sam", "chat_guid": "iMessage;+;chat77"}, ["Climbing", SAM, EVE], []),
    ({"to": "Just Sam", "chat_guid": "iMessage;+;chat88"}, ["Group", EVE], []),
    ({"to": "Sam", "chat_guid": "iMessage;+;chatNEW"}, ["chatNEW"], []),
    ({"to": SAM}, [SAM, "Sam Member"], [])])
def test_a_text_card_names_where_the_text_goes(card, texts, meta, shows, hides):
    _put(card, {"type": "imessage", "body": "On my way", **meta})
    got = _shown(card)["_target"]["label"]
    assert all(s in got for s in shows), got
    assert not any(s in got for s in hides)
    if meta["to"] not in ("Sam Member", SAM) or EVE in got:
        assert meta["to"] not in got       # a name that is not theirs is not theirs


def test_a_contact_name_is_the_viewers_own(card, texts):
    _put(card, {"type": "imessage", "body": "Hi", "handle": SAM})
    assert "Sam Member" not in _shown(card, viewer=ANN)["_target"]["label"]


def test_a_text_to_a_name_alone_is_not_sent(texts):
    with pytest.raises(draft_send.DraftSendError, match="names no phone number"):
        draft_send._send_imessage({"to": "Sam Member", "body": "Hi", "_sender_email": PAT})
    assert texts() == []


@pytest.mark.parametrize("meta,guid,handle", [
    ({"to": "Sam", "handle": SAM}, "", SAM), ({"to": SAM}, "", SAM),
    ({"to": "sam@example.org"}, "", "sam@example.org"),
    ({"to": "Sam", "chat_guid": f"iMessage;-;{SAM}"}, f"iMessage;-;{SAM}", ""),
    ({"to": "Climbers", "chat_guid": "iMessage;+;chat77"}, "iMessage;+;chat77", "")])
def test_ordinary_texts_still_go_out(texts, meta, guid, handle):
    draft_send._send_imessage({"body": "On my way", "_sender_email": PAT, **meta})
    assert [(r["chat_guid"], r["handle"], r["body"]) for r in texts()] == [(guid, handle, "On my way")]


def test_the_sent_line_names_where_the_text_went(texts):
    said = tasks._sent_recipient({"to": "Sam Member", "chat_guid": f"iMessage;-;{EVE}"}, "imessage")
    assert EVE in said and "Sam Member" not in said
