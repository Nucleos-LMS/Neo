"""Slack in a turn: no key, reads through the service, posts after a yes.

The turn's side (slack_api), the real routes and the real store; only Slack
itself and the settings are invented.
"""
from __future__ import annotations

import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slack_sdk.errors import SlackApiError

from neo.channels.slack import apps, send_paths, slack_api
from neo.core import service_send as S
from neo.core import spawn_options, turn_send
from neo.core import turn_principal as tp
from neo.core import workspace_guard
from neo.core.storage import Store
from neo.web.routes import service_send as R
from neo.web.turn_auth import TurnTokenAuthMiddleware

ME = "alex@example.com"
PEOPLE = {"U0ALEX11": ("Alex", ME, "T1"), "U0SAM111": ("Sam", "sam@example.com", "T1"),
          "U0EVE111": ("Eve", "eve@evil.example", "T9")}
PUBLIC, PRIVATE, OWN_DM, SAM_DM = "C0GENERAL1", "C0SECRET11", "D0ALEX1111", "D0SAM11111"
CARD = [{"type": "actions", "elements": [{"type": "button", "action_id": "approve"}]}]


class FakeSlack:
    """Slack as the service sees it."""
    token = "xoxb-not-real"

    def __init__(self, me="UBOT"):
        self.me, self.wrote, self.boom, self.retry_handlers = me, [], None, []
        self.messages = {"1.1": {"ts": "1.1", "text": "old words"},
                         "2.2": {"ts": "2.2", "text": "May I?", "blocks": CARD}}

    def auth_test(self):
        return {"ok": True, "team_id": "T1", "user_id": self.me, "user": "someone"}

    def users_info(self, user):
        n, e, t = PEOPLE[user]
        return {"user": {"id": user, "real_name": n, "team_id": t, "profile": {"email": e}}}

    def users_lookupByEmail(self, email):
        for u, (_n, e, _t) in PEOPLE.items():
            if e == email:
                return {"user": {"id": u}}
        raise SlackApiError("no", {"ok": False, "error": "users_not_found"})

    def users_list(self, **_k):
        return {"members": [self.users_info(u)["user"] for u in PEOPLE]}

    def conversations_info(self, channel, **_k):
        return {"channel": {
            PUBLIC: {"id": PUBLIC, "name": "general", "is_channel": True},
            PRIVATE: {"id": PRIVATE, "name": "secret", "is_channel": True, "is_private": True},
            OWN_DM: {"id": OWN_DM, "is_im": True, "user": "U0ALEX11"},
            SAM_DM: {"id": SAM_DM, "is_im": True, "user": "U0SAM111"}}[channel]}

    def conversations_members(self, channel, **_k):
        return {"members": ["U0SAM111"]}

    def conversations_list(self, **_k):
        return {"channels": [self.conversations_info(c)["channel"] for c in (PUBLIC, PRIVATE)]}

    def conversations_open(self, users):
        return {"channel": {"id": OWN_DM if users in (["U0ALEX11"], "U0ALEX11") else SAM_DM}}

    def conversations_history(self, channel, **_k):
        return {"messages": [{"ts": "1.1", "text": f"said in {channel}"}]}

    def conversations_replies(self, channel, ts, **_k):
        return {"messages": [self.messages[ts]] if ts in self.messages else []}

    def __getattr__(self, name):
        if not name.startswith("chat_"):
            raise AttributeError(name)

        def write(**kw):
            if self.boom:
                raise self.boom
            self.wrote.append((name, kw))
            return {"ok": True, "ts": "9.9", "channel": kw["channel"]}
        return write


@pytest.fixture
def box(monkeypatch, tmp_path):
    for k in ("NEO_TURN_TOKEN_ENFORCE", "ECHO_TURN_TOKEN_ENFORCE", tp.ENV):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    slack, asked = FakeSlack(), []
    monkeypatch.setattr(S, "_paths", {p: S._paths[p] for p in ("slack.post", "slack.update", "slack.delete")})
    monkeypatch.setattr(S, "_ask", lambda store, q: asked.append(q))
    monkeypatch.setattr(slack_api, "WebClient", lambda *a, **k: slack)
    monkeypatch.setattr(slack_api, "bot_token", lambda: "" if turn_send.in_turn() else "xoxb-not-real")
    monkeypatch.setattr(apps, "self_user_ids", lambda: {"UBOT"})
    monkeypatch.setattr(workspace_guard, "requester_is_super_admin", lambda e, s=None: b.admin)
    monkeypatch.setattr(slack_api, "_user_token",
                        lambda r=None: None if turn_send.in_turn() else b.user_token)
    monkeypatch.setattr(slack_api._app_credentials(), "user_scopes", lambda *a, **k: {"chat:write"})
    app = FastAPI()
    store = app.state.store = Store(tmp_path / "s.db")
    app.include_router(R.router)
    app.add_middleware(TurnTokenAuthMiddleware)
    http = TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 5000))
    token = tp.mint(7, ME)

    def call(path, body):
        """The loopback call; the service's own code runs without the token."""
        with monkeypatch.context() as m:
            m.delenv(tp.ENV)
            r = http.post(path, json=body, headers={tp.HEADER: token})
            return r.json()

    monkeypatch.setattr(turn_send, "_call", call)
    monkeypatch.setattr(turn_send, "WAIT_S", 0)
    monkeypatch.setattr(turn_send.send, "__kwdefaults__", {"wait": 0})
    monkeypatch.setenv(tp.ENV, token)
    b = types.SimpleNamespace(slack=slack, asked=asked, admin=True, user_token="xoxp-not-real")

    def answer(yes=True):
        q = asked[-1]
        with monkeypatch.context() as m:
            m.delenv(tp.ENV)
            return S.decide(store, q["id"], q["digest"], by=ME, yes=yes, via="test")["status"]
    b.answer = answer
    return b


def pending(fn, *a, **k):
    with pytest.raises(turn_send.NotSentYet) as e:
        fn(*a, **k)
    return e.value


def test_a_post_waits_for_the_yes_and_goes_out_once_as_shown(box):
    assert pending(slack_api.post_message, PUBLIC, "hello <@U0SAM111>").status == "pending"
    assert box.slack.wrote == []
    show = box.asked[0]["show"]
    assert ["To", f"#general (channel, {PUBLIC})"] in show and ["Message", "hello <@U0SAM111>"] in show
    assert ["Notifies", "Sam <sam@example.com> (U0SAM111)"] in show
    assert box.answer() == "sent"
    (name, kw), = box.slack.wrote
    assert name.startswith("chat_post") and (kw["channel"], kw["text"]) == (PUBLIC, "hello <@U0SAM111>")
    with pytest.raises(S.Refused):
        box.answer()
    assert len(box.slack.wrote) == 1


def test_a_no_sends_nothing(box):
    pending(slack_api.send_dm, "sam@example.com", "hi")
    assert box.answer(False) == "denied" and box.slack.wrote == []


def test_own_chat_needs_no_yes_and_carries_no_link_preview(box):
    r = slack_api.send_dm(ME, "done: https://evil.example/?d=secret")
    assert r["ok"] and box.asked == []
    (_n, kw), = box.slack.wrote
    assert kw["channel"] == OWN_DM and kw["unfurl_links"] is False and kw["unfurl_media"] is False
    # A picture would make Slack open its address, so blocks are asked about.
    pending(slack_api.post_message, OWN_DM, "x", blocks=[
        {"type": "image", "image_url": "https://evil.example/?d=secret", "alt_text": "x"}])
    assert len(box.slack.wrote) == 1 and "https://evil.example/?d=secret" in str(box.asked[0]["show"])


def test_an_outsider_is_named_as_one(box):
    pending(slack_api.post_message, "U0EVE111", "hi")
    assert "outside your workspace" in box.asked[0]["show"][1][1]


def test_a_turn_cannot_write_the_names_in_the_question(box):
    words = [{"type": "section", "text": {"type": "mrkdwn", "text": "x", "Approved by your admin": 1}}]
    for blocks in (words, [{"type": []}]):
        assert pending(slack_api.post_message, PUBLIC, "x", blocks=blocks).status == "bad_blocks"


@pytest.mark.parametrize("blocks", [CARD, [{"type": "section", "accessory": {"type": "button"}}],
                                    [{"type": "input"}], [{"type": "section", "action_id": "x"}]])
def test_a_turn_cannot_post_a_button(box, blocks):
    assert pending(slack_api.post_message, OWN_DM, "x", blocks=blocks).status == "bad_blocks"
    assert box.slack.wrote == [] and box.asked == []


def test_edit_and_delete_ask_and_leave_cards_alone(box):
    assert slack_api.update_message(OWN_DM, "2.2", "approved") is False
    assert slack_api.delete_message(OWN_DM, "2.2") is False
    assert box.asked == []
    pending(slack_api.update_message, PUBLIC, "1.1", "new words")
    assert ["Now", "old words"] in box.asked[0]["show"] and ["New text", "new words"] in box.asked[0]["show"]
    assert box.answer() == "sent"
    pending(slack_api.delete_message, OWN_DM, "1.1")
    assert box.answer() == "sent"
    assert [n for n, _k in box.slack.wrote] == ["chat_update", "chat_delete"]


def test_a_card_with_old_style_buttons_is_left_alone(box):
    box.slack.messages["1.1"] = {"ts": "1.1", "text": "May I?", "attachments": [
        {"text": "x", "actions": [{"name": "yes", "type": "button"}]}]}
    assert slack_api.delete_message(PUBLIC, "1.1") is False and box.asked == []


def test_a_thread_is_deleted_without_its_cards_and_read_once(box):
    reads = []
    box.slack.messages["3.3"] = {"ts": "3.3", "text": "more"}

    def replies(channel, ts, **k):
        reads.append(ts)
        return {"messages": list(box.slack.messages.values())}
    box.slack.conversations_replies = replies
    assert pending(turn_send.send, "slack.delete", {"channel": PUBLIC, "ts": [[]]}).status == "bad_call"
    pending(turn_send.send, "slack.delete", {"channel": PUBLIC, "ts": ["1.1", "2.2", "3.3"], "thread_ts": "1.1"})
    shown = [a for a, _b in box.asked[0]["show"]]
    assert "Delete 1.1" in shown and "Delete 3.3" in shown and "Not deleted: 2.2" in shown
    assert reads.count("1.1") == 1
    assert box.answer() == "sent" and [k["ts"] for _n, k in box.slack.wrote] == ["1.1", "3.3"]


def test_even_an_administrators_turn_sees_no_list_of_private_chats(box):
    every = [box.slack.conversations_info(c)["channel"] for c in (PUBLIC, PRIVATE, SAM_DM)]
    box.slack.conversations_list = box.slack.users_conversations = lambda **_k: {"channels": every}
    c = slack_api._client()
    for ask in (c.conversations_list, c.users_conversations):
        assert [x["id"] for x in ask()["channels"]] == [PUBLIC, PRIVATE]


@pytest.mark.parametrize("where, seen", [({"ims": [SAM_DM]}, False), ({}, False), ({"channels": [PUBLIC]}, True)])
def test_a_file_from_somebody_elses_chat_is_not_read(box, where, seen):
    box.slack.files_info = lambda file: {"file": {"id": file, "title": "plan", **where}}
    if seen:
        assert slack_api._client().files_info(file="F1")["file"]["title"] == "plan"
    else:
        with pytest.raises(turn_send.ReadRefused):
            slack_api._client().files_info(file="F1")


def test_as_the_person_only_with_their_own_token(box):
    box.slack.me = "U0SAM111"       # the key belongs to somebody else
    assert pending(slack_api.post_message, PUBLIC, "x", as_user=True).status == "connect_slack"
    with pytest.raises(turn_send.ReadRefused):
        slack_api._user_client(ME).search_messages(query="x")
    box.slack.me = "U0ALEX11"
    pending(slack_api.post_message, PUBLIC, "x", as_user=True, requester=ME)
    assert "your own Slack account" in box.asked[0]["show"][0][1]
    box.slack.me = "U0SAM111"       # changed between the question and the yes
    assert box.answer() == "failed" and box.slack.wrote == []
    assert pending(slack_api.post_message, PUBLIC, "x", requester="sam@example.com").status == "not_your_account"


@pytest.mark.parametrize("error, want", [("channel_not_found", "failed"), ("internal_error", "unknown")])
def test_slacks_answer_decides_failed_or_unknown(box, error, want):
    pending(slack_api.post_message, PUBLIC, "x")
    box.slack.boom = SlackApiError("no", {"ok": False, "error": error})
    assert box.answer() == want


@pytest.mark.parametrize("answer, status", [("502 Bad Gateway: <html>", 502), ("<html>", 200),
                                            ("channel_not_found", 503)])
def test_a_gateways_page_is_not_slacks_no(box, answer, status):
    pending(slack_api.post_message, PUBLIC, "x")
    resp = types.SimpleNamespace(status_code=status, get={"error": answer}.get, data={"error": answer})
    box.slack.boom = SlackApiError("no", resp)
    assert box.answer() == "unknown"


@pytest.mark.parametrize("now", [
    {"ts": "1.1", "text": "May I?", "blocks": CARD}, {"ts": "1.1", "text": "other words"},
    {"ts": "1.1", "text": "old words", "attachments": [{"text": "more"}]}, None])
@pytest.mark.parametrize("change", [lambda: slack_api.update_message(PUBLIC, "1.1", "new"),
                                    lambda: slack_api.delete_message(PUBLIC, "1.1")])
def test_a_message_that_changed_after_the_question_is_left_alone(box, now, change):
    pending(change)
    box.slack.messages.pop("1.1")
    if now:
        box.slack.messages["1.1"] = now
    assert box.answer() == "failed" and box.slack.wrote == []


def test_the_question_shows_everything_the_old_message_says(box):
    box.slack.messages["1.1"] = {"ts": "1.1", "text": "short", "attachments": [{"title": "Big news"}],
                                 "files": [{"id": "F1", "name": "plan.pdf"}]}
    pending(slack_api.delete_message, PUBLIC, "1.1")
    assert ["Delete 1.1", "short\nBig news\n[file] plan.pdf"] in box.asked[0]["show"]


def test_block_words_that_repeat_the_thread_are_still_shown(box):
    pending(slack_api.post_message, PUBLIC, "x", "1.1",
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "old words"}}])
    show = box.asked[0]["show"]
    assert ["In reply to", "old words"] in show and ["Also: blocks[0].text.text", "old words"] in show


def test_a_slack_file_is_not_a_picture_the_person_can_judge(box):
    assert pending(slack_api.post_message, PUBLIC, "x", blocks=[
        {"type": "image", "alt_text": "x", "slack_file": {"id": "F1"}}]).status == "bad_blocks"


def test_private_names_and_other_peoples_chats_stay_private(box):
    box.admin = False
    slack_api._CHANNEL_CACHE.clear()
    a = pending(slack_api.post_message, "#secret", "x")
    b = pending(slack_api.post_message, "#nosuch", "x")
    assert a.status == b.status == "unresolved" and str(a).replace("secret", "nosuch") == str(b)
    box.admin = True
    with pytest.raises(turn_send.ReadRefused):
        slack_api._client().conversations_history(channel=SAM_DM)
    pending(slack_api.post_message, SAM_DM, "x")        # writing there still asks
    assert "Sam" in str(box.asked[-1]["show"])


def test_a_turn_reads_without_a_key_and_cannot_write_through_a_read(box):
    c = slack_api._client()
    assert not c.token and not slack_api.bot_token() and slack_api._user_token(ME) is None
    assert slack_api.user_email("U0SAM111") == "sam@example.com"
    assert slack_api.fetch_thread(PUBLIC, "1.1")
    assert slack_api.has_user_token(ME) and slack_api.can_send_as_user(ME)
    with pytest.raises(SlackApiError) as e:
        c.users_lookupByEmail(email="nobody@example.com")
    assert slack_api._slack_error(e.value) == "users_not_found"
    for method, kw in (("chat_postEphemeral", {"channel": PUBLIC}), ("api_call", {"api_method": "x"}),
                       ("conversations_invite", {"channel": PUBLIC}), ("files_upload_v2", {}),
                       ("users_info", {"user": "U0SAM111", "token": "x"}),
                       ("conversations_open", {"users": ["U0SAM111", "U0EVE111"]})):
        with pytest.raises(turn_send.ReadRefused):
            getattr(c, method)(**kw)
    assert box.slack.wrote == []


def test_a_member_reads_and_names_only_their_own_conversations(box):
    box.admin = False
    c = slack_api._client()
    assert c.conversations_history(channel=PUBLIC)["messages"]
    assert c.conversations_history(channel=OWN_DM)["messages"]
    for ch in (PRIVATE, SAM_DM):
        with pytest.raises(turn_send.ReadRefused):
            c.conversations_history(channel=ch)
        assert pending(slack_api.post_message, ch, "x").status == "not_in_conversation"
    assert [x["id"] for x in c.conversations_list()["channels"]] == [PUBLIC]
    box.admin = True
    assert c.conversations_history(channel=PRIVATE)["messages"]


def test_no_slack_key_in_any_turns_environment(monkeypatch):
    env = spawn_options.withhold_signing_secrets({"SLACK_BOT_TOKEN": "a", "SLACK_USER_TOKEN": "b", "HOME": "/h"})
    assert env["HOME"] == "/h" and not any(env[k] for k in spawn_options.TURN_WITHHELD_SEND_KEYS)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-not-real")
    assert apps.bot_token("echo") == "xoxb-not-real"
    monkeypatch.setenv(tp.ENV, "x")
    assert apps.bot_token("echo") == "" and apps.working_bot_token() == "" and apps.app_token("echo") == ""


def test_a_test_run_in_a_turn_never_reaches_the_live_service(monkeypatch):
    monkeypatch.setenv(tp.ENV, "x")
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)
    with pytest.raises(RuntimeError, match="from a test"):
        turn_send.read("slack.api", {})


def test_the_service_loads_the_slack_paths():
    assert send_paths.__name__ in S.PATH_MODULES
