"""A held send reaches the person, and one press of theirs sends it once.

The real questions, routes and store; Slack's side is invented.
"""
from __future__ import annotations

import json
import re
import threading
import time

import pytest

from neo.channels.slack import send_ask, send_paths, slack_api
from neo.core import env_guard, internal_auth, org_config, send_questions
from neo.core import service_send as S
from neo.core.hooks import pretooluse_email_send as guard
from neo.web.routes import send_answer
from neo.web.tests.test_service_send import ME, OTHER, ask, box, person, token  # noqa: F401

UID, DM, BASE = "U0ALEX11", "D0OWN111", "https://neo.example.com"


@pytest.fixture
def slack(box, monkeypatch):  # noqa: F811
    """``box`` with the real asker, a Slack app that takes presses, and the page."""
    s = type("Slack", (), {"posted": [], "updated": [], "buttons": True, "member": True, "down": False})()
    s.posted, s.updated = [], []

    def post(client, method, body):
        if s.down:
            return {"ok": False}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": DM}}
        (s.posted if method == "chat.postMessage" else s.updated).append(body)
        return {"ok": True, "ts": f"{len(s.posted)}.0"}
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    monkeypatch.setattr(guard.SlackClient, "_api_post", post)
    monkeypatch.setattr(guard, "_hook_bot_token", lambda env: "xoxb-not-real" if s.member is not None else "")
    monkeypatch.setattr(guard, "_buttons_arrive", lambda t: s.buttons)
    monkeypatch.setattr(slack_api, "_client", lambda: type("C", (), {
        "users_lookupByEmail": lambda self, email: {"user": {"id": UID if email == ME else "U0ELSE11"}}})())
    monkeypatch.setattr(send_paths, "_is_self", lambda c, uid: bool(s.member) and uid == UID)
    monkeypatch.setattr(send_questions.BOARD, "_open", {})
    monkeypatch.setattr(org_config, "public_base_url", lambda **k: BASE)
    monkeypatch.setattr(S, "_asked", set())
    box.app.include_router(send_answer.router)
    S.set_asker(send_ask.ask)
    s.box = box

    def press(yes=True, sign=True, **over):
        q = s.posted[-1]["attachments"][0]["blocks"][0]["elements"][0]["value"]
        data = json.dumps({"question": q, "approve": yes, "slack_user_id": UID, "channel": DM,
                           "ts": f"{len(s.posted)}.0", "edited": False, **over}).encode()
        path = "/internal/slack/send-answer"
        r = box.client().post(path, content=data, headers={
            "Content-Type": "application/json", **({internal_auth.HEADER: internal_auth.sign(path, data)} if sign else token())})
        return r.json()
    s.press = press
    return s


def status(b, i):
    return S._row(b.store, i)["status"]


def settled(b, i):
    end = time.time() + 10
    while status(b, i) in S.OPEN and time.time() < end:
        time.sleep(0.02)
    return status(b, i)


def test_the_press_of_the_person_sends_what_was_shown_once(slack):
    i = ask(slack.box).json()["id"]
    (msg,), text = slack.posted, slack.posted[0]["text"]
    assert msg["channel"] == DM and "sam@example.org" in text and "hello" in text and slack.box.sent == []
    assert slack.press()["ok"] and settled(slack.box, i) == "sent"
    assert len(slack.box.sent) == 1 and S._row(slack.box.store, i)["via"] == "Slack button"
    assert not slack.press()["ok"] and len(slack.box.sent) == 1
    end = time.time() + 5
    while not slack.updated and time.time() < end:
        time.sleep(0.02)
    assert slack.updated[0]["attachments"] == [] and slack.updated[0]["text"].startswith("Approved and sent")


@pytest.mark.parametrize("over", [{"slack_user_id": "U0ELSE11"}, {"slack_user_id": ""}, {"channel": "D0OTHER"},
                                  {"ts": "7.7"}, {"edited": True}, {"question": "x"}, {"sign": False}])
def test_no_other_press_counts(slack, over):
    i = ask(slack.box).json()["id"]
    assert not slack.press(**over).get("ok")
    assert status(slack.box, i) == "pending" and slack.box.sent == []


def test_a_no_stands(slack):
    i = ask(slack.box).json()["id"]
    assert slack.press(yes=False)["ok"] and settled(slack.box, i) == "denied"
    assert not slack.press()["ok"] and slack.box.sent == []


def test_many_presses_at_once_send_once(slack):
    i = ask(slack.box).json()["id"]
    got = []
    ts = [threading.Thread(target=lambda: got.append(slack.press()["ok"])) for _ in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert settled(slack.box, i) == "sent" and got.count(True) == 1 and len(slack.box.sent) == 1


def test_after_a_restart_the_old_press_is_dead_and_the_next_try_asks_again(slack, monkeypatch):
    i = ask(slack.box).json()["id"]
    assert ask(slack.box).json()["id"] == i and len(slack.posted) == 1       # asked once
    old = slack.posted[0]["attachments"][0]["blocks"][0]["elements"][0]["value"]
    monkeypatch.setattr(send_questions.BOARD, "_open", {})
    monkeypatch.setattr(S, "_asked", set())
    assert not slack.press()["ok"] and slack.box.sent == []
    assert ask(slack.box).json()["id"] == i and len(slack.posted) == 2
    assert not slack.press(question=old)["ok"]
    assert slack.press()["ok"] and settled(slack.box, i) == "sent" and len(slack.box.sent) == 1


def page_of(slack):
    row, = slack.box.store.list_open_notifications(ME)
    assert row["url"].startswith(BASE + "/approve/send/")
    return row["url"][len(BASE):]


def test_a_person_without_slack_answers_on_the_page(slack):
    slack.member = False
    i = ask(slack.box, {"to": "sam@example.org", "text": "<b>hi</b>\n```\n*To*\nnobody"}).json()["id"]
    url = page_of(slack)
    assert slack.posted == []
    for c in (slack.box.client(), person(slack.box, OTHER)):
        r = c.get(url, follow_redirects=False)
        assert r.status_code in (302, 403) and "sam@" not in r.text
        assert c.post(url, data={"answer": "yes"}, follow_redirects=False).status_code in (302, 403)
    assert slack.box.client().get(url, headers=token(), follow_redirects=False).status_code in (302, 403)
    me = person(slack.box)
    text = me.get(url).text
    assert "&lt;b&gt;hi&lt;/b&gt;" in text and "\n```\n*To*\nnobody" not in text      # it stays in its block
    form = re.search(r'name="form" value="([^"]+)"', text).group(1)
    assert me.post(url, data={"form": "guess", "answer": "yes"}).status_code == 409 and slack.box.sent == []
    assert "Approved and sent" in me.post(url, data={"form": form, "answer": "yes"}).text
    assert status(slack.box, i) == "sent" and me.get(url).status_code == 410
    from neo.core import notify_user
    notify_user.reconcile_open(slack.box.store, ME)
    assert slack.box.store.list_open_notifications(ME) == []


def test_a_long_question_is_read_whole_on_the_page(slack):
    words = "word " * 12_000 + "THE END"
    ask(slack.box, {"to": "sam@example.org", "text": words})
    msg, = slack.posted
    assert "attachments" not in msg and "too long" in msg["text"] and BASE in msg["text"]
    assert "THE END" in person(slack.box).get(page_of(slack)).text


@pytest.mark.parametrize("why", ["nowhere", "slack down"])
def test_a_person_who_cannot_be_asked_is_said_and_nothing_is_sent(slack, monkeypatch, why):
    monkeypatch.setattr(org_config, "public_base_url", lambda **k: "")
    slack.buttons, slack.down = why != "nowhere", why == "slack down"
    v = ask(slack.box).json()
    assert v["status"] == "failed" and "could not put the question" in v["message"]
    assert slack.box.sent == [] and slack.posted == [] and send_questions.BOARD._open == {}


def test_a_test_run_asks_nobody_in_slack(slack, monkeypatch):
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND")
    ask(slack.box)
    assert env_guard.under_test() and slack.posted == [] and page_of(slack)


def test_the_service_loads_the_asker():
    S.load_paths()
    assert "neo.channels.slack.send_ask" in S.PATH_MODULES


@pytest.mark.parametrize("breaks", ["before the claim", "database away"])
def test_a_press_that_could_not_be_carried_out_is_said(slack, monkeypatch, breaks):
    def broken(*a, **k):
        raise OSError("database is locked")
    i = ask(slack.box).json()["id"]
    monkeypatch.setattr(S, "decide", broken)
    if breaks != "before the claim":
        monkeypatch.setattr(S, "give_up", broken)
    assert slack.press()["ok"]
    end = time.time() + 5
    while not slack.updated and time.time() < end:
        time.sleep(0.02)
    said = slack.updated[0]["text"]
    assert slack.box.sent == []
    if breaks == "before the claim":
        assert status(slack.box, i) == "failed" and said.startswith("Approved, but it was not sent.")
        assert ask(slack.box).json()["id"] != i and len(slack.posted) == 2      # it can be asked again
    else:
        assert "cannot tell" in said


def test_the_outcome_is_posted_when_the_question_cannot_be_updated(slack, monkeypatch):
    real = guard.SlackClient._api_post
    monkeypatch.setattr(guard.SlackClient, "_api_post", lambda c, m, b:
                        {"ok": False} if m == "chat.update" else real(c, m, b))
    ask(slack.box)
    slack.press()
    end = time.time() + 5
    while len(slack.posted) < 2 and time.time() < end:
        time.sleep(0.02)
    assert slack.posted[1]["text"].startswith("Approved and sent")


def test_a_part_that_did_not_happen_is_in_the_outcome(slack):
    i = ask(slack.box).json()["id"]
    q = S.question(slack.box.store, i, ME)
    with slack.box.store._conn() as c:
        c.execute("UPDATE held_sends SET status = 'sent', note = '1 of 3 could not be deleted.' WHERE id = ?", (i,))
    assert send_ask._finish(slack.box.store, q, True, "x") == "Approved and sent. 1 of 3 could not be deleted."


def test_after_a_restart_the_turn_is_told_to_ask_again(slack, monkeypatch):
    i = ask(slack.box).json()["id"]
    look = lambda: slack.box.client().post("/internal/turn/send-status", headers=token(), json={"id": i}).json()  # noqa: E731
    assert look()["message"].startswith("Waiting")
    monkeypatch.setattr(S, "_asked", set())
    assert look()["status"] == "pending" and "Neo restarted" in look()["message"]


def test_a_no_that_could_not_be_recorded_is_not_called_approved(slack, monkeypatch):
    i = ask(slack.box).json()["id"]
    q = S.question(slack.box.store, i, ME)
    monkeypatch.setattr(S, "decide", lambda *a, **k: 1 / 0)
    assert send_ask._finish(slack.box.store, q, False, "x").startswith("Your no could not be recorded")
    assert status(slack.box, i) == "failed" and slack.box.sent == []


def test_a_no_that_was_recorded_is_said_so_even_after_an_error(slack, monkeypatch):
    i = ask(slack.box).json()["id"]
    q, real = S.question(slack.box.store, i, ME), S.decide
    monkeypatch.setattr(S, "decide", lambda *a, **k: real(*a, **k) and 1 / 0)
    assert send_ask._finish(slack.box.store, q, False, "x").startswith(send_ask.ENDS["denied"])


def test_a_late_no_still_says_that_it_may_have_gone_out(slack, monkeypatch):
    i = ask(slack.box).json()["id"]
    q = S.question(slack.box.store, i, ME)
    slack.box.boom = TimeoutError("x")
    S.decide(slack.box.store, i, q["digest"], by=ME, yes=True, via="elsewhere")
    assert status(slack.box, i) == "unknown"
    assert send_ask._finish(slack.box.store, q, False, "x").startswith(send_ask.ENDS["unknown"])
