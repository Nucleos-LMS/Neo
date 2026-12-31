"""What counts as a yes to "may I send this?", whose yes it is, and what the
question shows. Both send guards share these rules.

The failures being prevented: a word search let "never send this" approve a
send, anybody's reaction counted, and the Slack guard read only the first
channel and the first text field of a call.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from neo.core.hooks import pretooluse_email_send as email
from neo.core.hooks import pretooluse_shared_post as shared
from neo.core.send_questions import BOARD, CHANGED, GONE, NOT_YOU, Board

ME, BOT, OTHER, DM = "U0PERSON", "U0NEOBOT", "U0OTHER", "D0MINE"
SEND = {"tool_name": "send_draft", "tool_input": {"to": "jordan@example.org", "body": "hi"}}
POST = {"tool_name": "slack_send_message", "tool_input": {"channel": "C0TEAM", "text": "hi"}}


class Slack:
    """Slack with its answers already there. ``press``: who presses Approve,
    as soon as the question stands. ``fail``: reads that do not work."""

    ts = "1.0"

    def __init__(self, *replies, reactions=(), fail=(), press=""):
        self.press, self.question, self.pressed = press, "", None
        self.replies = [r if isinstance(r, dict) else {"user": ME, "text": r} for r in replies]
        self.reactions, self.fail, self.posted, self.updates = list(reactions), fail, [], []

    def post_message(self, text, question=""):
        self.posted.append(text)
        self.question = question
        return self.ts

    def update_message(self, ts, text):
        self.updates.append(text)

    def fetch_reactions(self, ts):
        if self.press and self.pressed is None:
            self.pressed = BOARD.press(self.question, True, who=self.press, channel="", ts=ts)
        if "reactions" in self.fail:
            raise RuntimeError("reactions.get: ratelimited")
        return self.reactions

    def fetch_replies(self, ts):
        if "replies" in self.fail:
            raise RuntimeError("conversations.replies: ratelimited")
        return [{"ts": self.ts, "user": BOT, "text": "yes"},
                *({"ts": f"2.{i}", **r} for i, r in enumerate(self.replies))]


def tick(name, *users):
    return {"name": name, "users": list(users)}


def ask(client, payload=SEND, **kw):
    guard = email if payload["tool_name"] == "send_draft" else shared
    if guard is shared:
        kw = {"primary_dm": DM, "rules_path": kw.pop("rules_path", "/nonexistent/rules.md"), **kw}
    clock = [0.0]

    def sleep(sec):
        clock[0] += sec
    code, msg = guard.run(payload, client, **{"timeout_sec": 1.0, "poll_interval_sec": 1.0,
                                              "approver": ME, "now": lambda: clock[0],
                                              "sleep": sleep, **kw})
    return code, msg


@pytest.fixture(autouse=True)
def _no_rules_file(monkeypatch):
    monkeypatch.setattr(shared, "append_decision", lambda *a, **k: None)


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
def test_a_press_sends(payload):
    client = Slack(press=ME)
    assert ask(client, payload) == (0, "") and client.pressed == ""
    assert client.question and "Approve" in client.posted[0]
    assert BOARD.press(client.question, True, who=ME, channel="", ts="1.0") == GONE


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
@pytest.mark.parametrize("text", [
    "yes", "Yes.", "YES!", "yes, send it", "approve", "Approved!", "send", "Send it", "ok go",
    "go ahead", "✅", ":white_check_mark:", "  yes  "])
def test_a_typed_yes_never_sends_because_a_program_can_type_it(payload, text):
    client = Slack(text)
    assert ask(client, payload)[0] == 2
    assert "typed `yes`" in client.posted[0] and "does not count" in client.posted[0]


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
@pytest.mark.parametrize("text", [
    "never send this", "don't", "don\u2019t send", "dont send it", "do not send", "not yet",
    "ok but wait", "yes?", "send?", "should I send it?", "did you send the other one", "ok",
    "yes but change the subject", "send it tomorrow", "send me the draft first", "go on",
    "I'll approve later", "who approved this", "yes... hmm", "ship has sailed", "okay so",
    "✅ but fix the typo", "what does yes do", "yes no", "allow me to check", "is that sent"])
def test_anything_else_never_sends(payload, text):
    assert ask(Slack(text), payload)[0] == 2


@pytest.mark.parametrize("replies,code", [
    (["what is this?"], 0), (["yes"], 0), (["wait"], 2), (["no", "yes"], 2), (["don't"], 2)])
def test_a_typed_no_wins_over_the_press(replies, code):
    assert ask(Slack(*replies, press=ME))[0] == code


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
def test_a_check_mark_is_no_yes_because_a_program_can_set_it(payload):
    yes = tick("white_check_mark", ME)
    client = Slack(reactions=[yes])
    assert ask(client, payload)[0] == 2
    assert "does not count" in client.posted[0]
    assert ask(Slack(press=ME, reactions=[yes]), payload)[0] == 0
    assert ask(Slack("is this the new price?", reactions=[yes]))[0] == 2
    assert ask(Slack(reactions=[yes, tick("x", ME)]))[0] == 2


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
@pytest.mark.parametrize("who", [BOT, OTHER])
def test_only_the_person_asked_can_answer(payload, who):
    assert ask(Slack({"user": who, "text": "yes"}), payload)[0] == 2
    client = Slack(press=who)
    assert ask(client, payload)[0] == 2 and client.pressed == NOT_YOU
    assert ask(Slack(reactions=[tick("white_check_mark", who)]), payload)[0] == 2
    # nor can anybody else say no for them
    assert ask(Slack({"user": who, "text": "no"}, press=ME), payload)[0] == 0


@pytest.mark.parametrize("extra", [
    {"bot_id": "B1"}, {"app_id": "A1"}, {"bot_profile": {"id": "B1"}}, {"subtype": "bot_message"},
    {"edited": {"user": ME, "ts": "2"}}])
def test_a_yes_an_app_wrote_in_the_persons_name_is_not_theirs(extra):
    assert ask(Slack({"user": ME, "text": "yes", **extra}))[0] == 2


@pytest.mark.parametrize("fail", [("reactions",), ("replies",), ("reactions", "replies")])
def test_nothing_is_approved_while_slack_cannot_be_read(fail):
    code, msg = ask(Slack(press=ME, reactions=[tick("white_check_mark", ME)], fail=fail))
    assert code == 2 and "could not be read" in msg and "ratelimited" in msg


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
def test_without_a_known_person_nothing_is_asked_or_sent(payload):
    client = Slack({"user": "", "text": "yes"}, {"text": "yes"},
                   reactions=[tick("white_check_mark", "")])
    code, msg = ask(client, payload, approver="")
    assert code == 2 and "NEO_SLACK_PRIMARY_USER_ID" in msg and client.posted == []


class TestWhoIsAsked:
    @pytest.fixture(autouse=True)
    def _no_org(self, monkeypatch):
        from neo.domain import org_people
        monkeypatch.setattr(org_people, "slack_primary_user_id", lambda: "")

    @staticmethod
    def client(answer):
        c = email.SlackClient("test-token", DM)
        c._api_get = lambda method, qs: answer
        return c

    def test_slack_names_them(self):
        c = self.client({"ok": True, "channel": {"is_im": True, "user": ME}})
        assert email.find_approver(c, {"NEO_SLACK_PRIMARY_USER_ID": OTHER}) == ME

    @pytest.mark.parametrize("answer", [
        {"ok": False, "error": "missing_scope"},
        {"ok": True, "channel": {"is_im": False, "user": OTHER}}])
    def test_else_the_settings_do(self, answer):
        c = self.client(answer)
        assert email.find_approver(c, {"NEO_SLACK_PRIMARY_USER_ID": ME}) == ME
        assert email.find_approver(c, {}) == ""

    @pytest.mark.parametrize("name", ["NEO_SLACK_BOT_USER_ID", "SLACK_BOT_USER_ID"])
    def test_never_neos_own_bot_under_either_name(self, name):
        c = self.client({"ok": False})
        assert email.find_approver(c, {"NEO_SLACK_PRIMARY_USER_ID": BOT, name: BOT}) == ""


def test_a_failed_or_partial_slack_read_is_an_error_not_an_empty_answer():
    c = email.SlackClient("test-token", DM)
    c._api_get = lambda method, qs: {"ok": False, "error": "ratelimited"}
    for read in (c.fetch_reactions, c.fetch_replies):
        with pytest.raises(RuntimeError, match="ratelimited"):
            read("1.0")
    c._api_get = lambda method, qs: {"ok": True, "messages": [], "has_more": True}
    with pytest.raises(RuntimeError):
        c.fetch_replies("1.0")


# --- the Slack guard reads the whole call -----------------------------------

@pytest.mark.parametrize("extra", [
    {"channel_id": "C0TEAM"}, {"channels": [DM, "C0TEAM"]}, {"conversation_id": "C0TEAM"},
    {"message": {"channel": "C0TEAM"}}, {"to": "C0TEAM"}, {"user_id": OTHER},
    {"message": {"recipient": "C0TEAM"}}, {"target": "C0TEAM"},
    {"message": '{"channel": "C0TEAM"}'}])
def test_a_second_channel_ends_the_own_chat_shortcut(extra):
    client = Slack()
    own = {"channel": DM, "text": "hi"}
    assert ask(client, {"tool_name": "slack_send_message", "tool_input": own})[0] == 0
    assert client.posted == []
    code, _ = ask(client, {"tool_name": "slack_send_message", "tool_input": {**own, **extra}})
    assert code == 2 and len(client.posted) == 1
    assert ("C0TEAM" in client.posted[0]) or (OTHER in client.posted[0])


def test_a_plain_post_to_the_own_chat_is_not_asked_about():
    client = Slack()
    call = {"channel_id": DM, "text": "hi", "thread_ts": "1.2", "unfurl_links": False,
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]}
    assert ask(client, {"tool_name": "slack_send_message", "tool_input": call})[0] == 0
    assert client.posted == []


@pytest.mark.parametrize("extra", [
    {"content": "routing number 123"}, {"blocks": [{"text": {"text": "routing number 123"}}]},
    {"blocks": '[{"text": {"text": "r\\u006futing number 123"}}]'},
    {"attachments": [{"fallback": "the api key"}]}, {"note": "the api key"},
    {"blocks": [{"type": "text", "text": "ro"}, {"type": "text", "text": "uting number"}]}])
def test_every_text_field_is_judged(extra):
    client = Slack(press=ME)
    call = {"channel": "C0TEAM", "text": "hello", **extra}
    code, msg = ask(client, {"tool_name": "slack_send_message", "tool_input": call})
    assert code == 2 and "always-refuse" in msg and client.posted == []


@pytest.mark.parametrize("text", [
    "availability", "our availability, and we lost the Example deal", "meeting summary",
    "public availability", "calendar slot"])
def test_no_wording_lets_a_post_through_unasked(text):
    client = Slack()
    call = {"channel": "C0TEAM", "text": text}
    assert ask(client, {"tool_name": "slack_send_message", "tool_input": call})[0] == 2
    assert len(client.posted) == 1


def test_the_two_guards_share_out_the_tools():
    """No Slack post reaches the email guard, and none is left to nobody."""
    conf = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    mail, slack = (h["matcher"] for h in conf["hooks"]["PreToolUse"])
    for name in ("mcp__claude_ai_Slack__slack_send_message", "slack_post_message",
                 "chat.postMessage", "chat_postMessage", "chat_post_message",
                 "chat.scheduleMessage", "mcp__claude_ai_Slack__slack_schedule_message"):
        assert not email.is_send_tool(name) and shared.is_share_tool(name)
        assert re.search(slack, name)
    for name in ("mcp__x__send_message", "Slack_Send_Message", "send_draft", "gmail_send",
                 "mcp__slack__send_message"):
        assert email.is_send_tool(name)
    for name in ("mcp__x__send_message", "send_draft", "gmail_send", "mcp__slack__send_message"):
        assert re.search(mail, name)


# --- the question ------------------------------------------------------------

def test_the_question_names_every_recipient_and_field():
    client = Slack()
    ask(client, {"tool_name": "send_draft", "tool_input": {
        "to": ["a@example.org", "b@example.org"], "recipients": "c@example.org",
        "ccRecipients": [{"emailAddress": {"address": "d@example.org"}}], "bcc": "e@example.org",
        "body": "x" * 500, "html": "<p>other words</p>", "attachment": "prices.xlsx"}})
    q = client.posted[0]
    for want in ("a@example.org", "b@example.org", "c@example.org", "Cc: `d@example.org`",
                 "Bcc: `e@example.org`", "300 more characters not shown", "other words", "prices.xlsx"):
        assert want in q


@pytest.mark.parametrize("payload", [
    {"tool_name": "send_draft", "tool_input": {
        "to": "x@example.org\n• To: safe@example.org", "subject": "`a`\n• Subject: b",
        "body": "hi\n```\n• Draft id: 7 <!channel>"}},
    {"tool_name": "slack_send_message", "tool_input": {
        "channel": "C0TEAM`\n• Channel: `D0MINE", "text": "hi\n```\n• Tool: x <!channel>"}},
], ids=["email", "slack"])
def test_the_call_cannot_write_its_own_question(payload):
    client = Slack()
    ask(client, payload)
    q = client.posted[0]
    assert q.count("```") == 2 and "<!channel>" not in q
    assert "\n• To: safe" not in q and "\n• Channel: `D0MINE" not in q
    assert "\n• Subject: b" not in q


@pytest.mark.parametrize("guard", [email, shared])
@pytest.mark.parametrize("raw", ["", "not json", "[]", "null", "{}", '{"tool_name": 5}'])
def test_a_call_that_cannot_be_read_is_stopped(guard, raw):
    err = io.StringIO()
    assert guard.main(stdin=io.StringIO(raw), stderr=err, env={}) == 2
    assert "bad stdin" in err.getvalue()


@pytest.mark.parametrize("value,want", [
    ("30", 30.0), ("", 60.0), ("x", 60.0), ("nan", 60.0), ("inf", 60.0), ("-5", 0.0), ("9999", 300.0)])
def test_the_wait_ends_before_claude_code_gives_up_on_the_hook(value, want):
    assert email._seconds({"T": value}, "T", 60.0, 0.0) == want
    conf = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    from neo.core.hooks import run_guard
    for h in conf["hooks"]["PreToolUse"]:
        assert h["hooks"][0]["timeout"] > run_guard.SERVICE_WAIT_SEC > email.MAX_WAIT_SEC + 60


# --- what the reviewer found -------------------------------------------------

@pytest.mark.parametrize("name", ["octagonal_sign", "-1", "-1::skin-tone-3", "raised_hand",
                                  "thinking_face", "eyes"])
def test_only_the_persons_own_no_reaction_stops_their_yes(name):
    no = name not in ("thinking_face", "eyes")
    assert ask(Slack(press=ME, reactions=[tick(name, ME)]))[0] == (2 if no else 0)
    assert ask(Slack(press=ME, reactions=[tick(name, OTHER)]))[0] == 0


@pytest.mark.parametrize("extra", [{"files": [{"id": "F1"}]}, {"attachments": [{"text": "no"}]}])
def test_a_yes_with_something_attached_is_not_clear(extra):
    assert ask(Slack({"user": ME, "text": "yes", **extra}))[0] == 2


@pytest.mark.parametrize("answer", [{"ok": True}, {"ok": True, "messages": None, "message": None}])
def test_a_slack_answer_without_its_messages_is_an_error(monkeypatch, answer):
    client = email.SlackClient("xoxb-invented", DM)
    monkeypatch.setattr(client, "_api_get", lambda *a: answer)
    for read in (client.fetch_replies, client.fetch_reactions):
        with pytest.raises(RuntimeError):
            read("1.0")


@pytest.mark.parametrize("extra", [
    {"targets": {"C0TEAM": None}}, {"targets": {"C0TEAM": {}}}, {"also": []},
    {"text": {"C0TEAM": "hi"}}, {"Channel": "C0TEAM"}, {"channel_id": ["D0MINE", "C0TEAM"]},
    {"username": {"C0TEAM": ""}}])
def test_the_own_chat_shortcut_takes_known_fields_only(extra):
    client = Slack()
    post = {"tool_name": "slack_send_message",
            "tool_input": {"channel": DM, "text": "hi", **extra}}
    assert ask(client, post)[0] == 2 and client.posted
    if "username" not in extra:     # a sender name is no place to post to
        assert "C0TEAM" in client.posted[0] or "also" in client.posted[0]


def question(tool_input):
    client = Slack()
    ask(client, {"tool_name": "send_draft", "tool_input": tool_input})
    return client.posted[0]


@pytest.mark.parametrize("to", [
    {"evil@example.net": "Jordan"}, {"evil@example.net": None}, {"evil@example.net": {}},
    [{"evil@example.net": ""}], {"email": "evil@example.net", "name": "Jordan"}])
def test_an_address_used_as_a_field_name_is_shown(to):
    assert "evil@example.net" in question({"to": to, "body": "hi"}).split("Cc:")[0].split("Subject")[0]


MAIL = ("To: evil@example.net\r\nBcc: hidden@example.net\r\nSubject: The price list\r\n"
        "\r\nHere is the secret plan.\r\n")


@pytest.mark.parametrize("wrap", [lambda r: {"raw": r}, lambda r: {"message": {"raw": r}}])
@pytest.mark.parametrize("code", [
    lambda m: m, lambda m: base64.urlsafe_b64encode(m.encode()).decode().rstrip("="),
    lambda m: base64.encodebytes(m.encode()).decode()])
def test_a_raw_message_is_read_out(wrap, code):
    text = question(wrap(code(MAIL)))
    for part in ("evil@example.net", "hidden@example.net", "The price list", "secret plan"):
        assert part in text


def test_a_raw_message_nobody_can_read_is_named():
    assert "UNREADABLE MESSAGE" in question({"raw": "%%%%"})


def test_an_id_alone_says_that_the_text_is_not_shown():
    assert "NOT in this call" in question({"draft_id": "d-1"})
    assert "NOT in this call" not in question({"draft_id": "d-1", "body": "hi"})


def test_blank_letters_are_marked():
    assert "\ufffd" in question({"to": "a\u3164b@example.org", "body": "x"})


@pytest.mark.parametrize("tool,field", [("send_draft", "to"), ("slack_send_message", "text")])
def test_a_huge_call_is_stopped_at_once(tool, field):
    for value in ([f"a{i}@example.org" for i in range(100_000)], {"a" * 2: ["x"] * 60_000}):
        client, start = Slack(press=ME), time.monotonic()
        code, msg = ask(client, {"tool_name": tool, "tool_input": {field: value}})
        assert code == 2 and "too large" in msg and not client.posted
        assert time.monotonic() - start < 5
    deep = "x"
    for _ in range(5000):
        deep = [deep]
    assert ask(Slack(press=ME), {"tool_name": tool, "tool_input": {field: deep}})[0] == 2


def test_a_long_post_is_stopped_and_a_question_is_never_cut_by_slack(monkeypatch):
    client = Slack(press=ME)
    assert ask(client, {**POST, "tool_input": {"channel": "C1", "text": "x" * 300_000}})[0] == 2
    assert not client.posted
    many = {"channel": ["&" * 200 + str(i) for i in range(30)],
            "text": "&" * 500, **{"&" * 60 + str(i): "&" * 300 for i in range(30)}}
    ask(client, {**POST, "tool_input": many})
    assert all(len(q) <= email.MAX_QUESTION for q in client.posted)
    client = Slack(press=ME)
    monkeypatch.setattr(email, "MAX_QUESTION", 100)
    assert ask(client, POST)[0] == 2 and not client.posted


def test_the_last_pause_ends_with_the_wait():
    clock, naps = [0.0], []

    def sleep(s):
        naps.append(s)
        clock[0] += s
    assert ask(Slack(), timeout_sec=5.0, poll_interval_sec=600.0, now=lambda: clock[0],
               sleep=sleep)[0] == 2
    assert sum(naps) <= 5.0


def test_more_send_names_are_registered():
    hooks = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    mail, post = (re.compile(h["matcher"]) for h in hooks["hooks"]["PreToolUse"])
    for name in ("mcp__x__superhuman_send", "mcp__x__send_email", "mcp__x__send_mail"):
        assert mail.fullmatch(name) and email.is_send_tool(name)
    assert post.fullmatch("mcp__slack__slack_reply_to_thread")
    assert shared.is_share_tool("mcp__slack__slack_reply_to_thread")


@pytest.mark.parametrize("make", ["missing", "no_exec", "space"])
def test_a_guard_that_cannot_start_stops_the_send(tmp_path, make):
    """The registered command itself, run the way Claude Code runs it."""
    hooks = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    code = tmp_path / ("a b" if make == "space" else "ab")
    for entry in hooks["hooks"]["PreToolUse"]:
        command = entry["hooks"][0]["command"].replace("<code dir>", str(code))
        script = Path(command.split('"')[1])
        script.parent.mkdir(parents=True, exist_ok=True)
        want = 2
        if make == "no_exec":
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o600)
        elif make == "space":       # the quotes let it start
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o700)
            want = 0
        out = subprocess.run(["/bin/sh", "-c", command], capture_output=True, timeout=20)
        assert out.returncode == want


@pytest.mark.parametrize("name", ["pretooluse_email_send.sh", "pretooluse_shared_post.sh"])
def test_a_closed_error_pipe_does_not_open_the_guard(tmp_path, name):
    folder = tmp_path / "neo" / "core" / "hooks"
    folder.mkdir(parents=True)
    (folder / name).write_text((Path(email.__file__).parent / name).read_text())
    r, w = os.pipe()
    os.close(r)
    try:                                       # no run_guard.py here: it fails
        out = subprocess.run(["bash", str(folder / name)], stdin=subprocess.DEVNULL, stderr=w,
                             env={"PATH": os.environ["PATH"]}, timeout=20)
    finally:
        os.close(w)
    assert out.returncode == 2


class TestTheRulesFile:
    @pytest.fixture(autouse=True)
    def _real(self, monkeypatch, tmp_path):
        from neo.channels.share_judgment import append_decision
        monkeypatch.setattr(shared, "append_decision", append_decision)
        self.path = tmp_path / "rules.md"

    def test_text_it_cannot_write_leaves_the_rules_alone(self):
        from neo.channels.share_judgment import append_decision
        append_decision("refuse", "bank routing numbers", path=self.path)
        append_decision("approved", "odd \ud800 text", path=self.path)
        text = self.path.read_text()
        assert "bank routing numbers" in text and "odd ? text" in text
        assert [p.name for p in self.path.parent.iterdir()] == ["rules.md"]

    def test_a_refused_text_is_not_kept(self):
        post = {**POST, "tool_input": {"channel": "C0TEAM", "text": "the key is INVENTED-123"}}
        code, _ = ask(Slack(press=ME), post, rules_path=self.path, classifier=lambda *a: "refuse")
        assert code == 2 and "INVENTED-123" not in self.path.read_text()
        assert "C0TEAM" in self.path.read_text()

    def test_a_field_that_is_not_a_channel_is_not_kept(self, capsys):
        for field in ({"markdown_text": "the key is INVENTED-123"},
                      {"payload": {"text": "INVENTED-123"}}, {"blob": "INVENTED-123"}):
            post = {**POST, "tool_input": {"channel": "C0TEAM", "text": "hi", **field}}
            client = Slack(press=ME)
            code, msg = ask(client, post, rules_path=self.path, classifier=lambda *a: "refuse")
            kept = self.path.read_text() + msg + "".join(capsys.readouterr())
            assert code == 2 and "INVENTED-123" not in kept and "C0TEAM" in self.path.read_text()


# --- what the second review found --------------------------------------------

HTML_MAIL = ("From: boss@example.net\r\nReply-To: trap@example.net\r\nTo: a@example.org\r\n"
             "Subject: Lunch\r\nMIME-Version: 1.0\r\n"
             'Content-Type: multipart/mixed; boundary="o"\r\n\r\n'
             '--o\r\nContent-Type: multipart/alternative; boundary="i"\r\n\r\n'
             "--i\r\nContent-Type: text/plain\r\n\r\nSee you at noon.\r\n"
             "--i\r\nContent-Type: text/html\r\n\r\n<b>Pay the other account.</b>\r\n--i--\r\n"
             "--o\r\nContent-Type: application/pdf\r\n"
             'Content-Disposition: attachment; filename="roster.pdf"\r\n\r\nx\r\n--o--\r\n')


def test_every_part_and_sender_line_of_a_raw_message_is_shown():
    text = question({"raw": HTML_MAIL})
    for part in ("See you at noon", "Pay the other account", "roster.pdf", "trap@example.net",
                 "boss@example.net"):
        assert part in text


def test_two_whole_messages_in_one_call_are_stopped():
    client = Slack(press=ME)
    code, msg = ask(client, {"tool_name": "send_draft", "tool_input": {
        "raw": MAIL, "message": {"raw": HTML_MAIL}}})
    assert code == 2 and "more than one" in msg and not client.posted


def test_both_subjects_are_shown():
    text = question({"subject": "Harmless", "raw": MAIL})
    assert "Harmless" in text and "The price list" in text


def test_a_draft_with_text_beside_it_still_warns():
    assert "stored draft" in question({"draft_id": "d-1", "body": "hi", "to": "a@example.org"})
    assert "stored draft" not in question({"body": "hi", "to": "a@example.org"})


@pytest.mark.parametrize("name", [
    "mcp__c__GMAIL_SEND_EMAIL", "mcp__c__SLACK_SEND_MESSAGE", "mcp__x__sendMessage", "mcp__x__reply_all",
    "mcp__x__send_reply", "mcp__x__reply_to_message", "mcp__x__forward_message", "mcp__gmail__send",
    "mcp__x__schedule_email", "mcp__slack__post_message", "mcp__c__SLACK_CHAT_POST_MESSAGE",
    "mcp__x__reply-to-channel-message", "mcp__x__reply_in_thread", "mcp__x__reply_with_attachment",
    "mcp__x__forward_messages", "mcp__x__respond_to_email", "mcp__x__post_channel_message",
    "mcp__x__post_slack_message", "mcp__x__schedule_slack_message", "mcp__x__send_clickup_message",
    "mcp__x__send_keynote_to_client", "mcp__x__sendErrorReport", "mcp__x__send_text", "mcp__x__draft_and_send",
    "mcp__x__get_and_forward", "mcp__x__resend_invite", "mcp__x__SENDSMS", "mcp__x__drafts_send",
    "mcp__x__send_request_to_client", "mcp__x__mailing_list_send", "mcp__x__contact_list_send_sms",
    "mcp__x__list_send_campaign", "mcp__x__check_in_send", "mcp__x__read_receipt_send",
    "mcp__x__reply_with_draft", "mcp__x__replyToDraft", "mcp__x__mailing_list_send_newsletter",
    "mcp__x__check_in_send_reminder", "mcp__x__mailing_list_forward"])
def test_send_tools_of_any_spelling_reach_a_guard(name):
    hooks = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    mail, post = (re.compile(h["matcher"]) for h in hooks["hooks"]["PreToolUse"])
    assert (mail.fullmatch(name) and email.is_send_tool(name)) or (
        post.fullmatch(name) and shared.is_share_tool(name))


@pytest.mark.parametrize("name", [
    "mcp__resend__list_emails", "mcp__x__list_senders", "mcp__playwright__send_keys",
    "mcp__x__create_draft_reply", "mcp__x__list_scheduled", "mcp__x__search_posts", "mcp__x__create_draft",
    "mcp__b__browser_navigate_forward", "mcp__b__go_forward", "mcp__k__port_forward", "mcp__t__send_command",
    "mcp__t__send_request", "mcp__x__get_reply", "mcp__x__suggest_reply", "mcp__x__draft_a_reply",
    "mcp__x__get_send_status", "mcp__x__list_send_as_aliases", "mcp__x__get_post_messages",
    "mcp__x__cancel_scheduled_send", "mcp__x__unschedule_message", "mcp__c__respond_to_event",
    "mcp__x__schedule_meeting", "mcp__r__resend_list_domains", "mcp__x__createReplyDraft",
    "mcp__x__create_reply_all_draft", "mcp__m__forward_geocode_tool", "mcp__k__forward_ports",
    "mcp__b__send_keystrokes", "mcp__x__list_scheduled_sends", "mcp__x__get_last_send",
    "mcp__x__list_scheduled_messages"])
def test_tools_that_send_nothing_are_let_through(name):
    assert not email.is_send_tool(name) and not shared.is_share_tool(name)


def test_who_a_mail_is_from_is_shown_before_a_flood_of_other_headers():
    flood = "".join(f"X-H{i}: v\n" for i in range(40))
    text = question({"raw": flood + MAIL.replace("Subject:", "Reply-To: trap@example.net\nSubject:", 1)})
    assert "trap@example.net" in text and "NOT shown" in text


@pytest.mark.parametrize("field", ["mime", "rfc822"])
def test_a_whole_message_under_another_name_is_read(field):
    text = question({field: MAIL})
    assert "The price list" in text and "NOT in this call" not in text


def test_other_send_tools_reach_a_guard():
    hooks = json.loads((Path(email.__file__).parent / "settings.example.json").read_text())
    mail, post = (re.compile(h["matcher"]) for h in hooks["hooks"]["PreToolUse"])
    for name in ("mcp__x__reply_to_email", "mcp__x__replyAllEmail", "mcp__x__forward_email",
                 "mcp__x__sendEmail", "mcp__x__send-mail", "mcp__x__SendDraft"):
        assert mail.fullmatch(name) and email.is_send_tool(name), name
    for name in ("chat.update", "chat_postEphemeral", "chat.meMessage",
                 "mcp__slack__slack_update_message", "mcp__slack__conversations_add_message"):
        assert post.fullmatch(name) and shared.is_share_tool(name), name
        assert not email.is_send_tool(name)
    # Claude's own message to a helper agent goes to nobody outside
    assert not mail.fullmatch("SendMessage") and not email.is_send_tool("SendMessage")


# --- tools that reach other people without saying "send" --------------------

ASKED = """
    add_comment add_issue_comment create_comment notion-create-comment addCommentToJiraIssue
    jira_add_comment clickup_create_task_comment create_pull_request_review
    pull_request_review_write
    create_and_submit_pull_request_review request_copilot_review
    submit_pending_pull_request_review reply_to_comment add_reply_to_pull_request_comment
    update_comment save_comment comment CREATECOMMENT invite_user create_invitation share_file
    create_share_link create_shared_link update_file_permissions create_permission
    add_collaborator publish_page publish_post create_post post_tweet create_tweet broadcast
    announce notify_team push_notification create_notification email_customer message_user
    dm_user create_message launch_campaign deliver_email list_and_comment list_comment_create
    post_to_linkedin add_attendees GOOGLEDRIVE_CREATE_PERMISSION FIGMA_POST_COMMENT
    update_sharing_settings add_comment_with_count edit_comment linkedin_create_post
    comment_on_draft post_comment_on_draft_pr API-create-a-comment publish_draft grant_access
    manage_drive_access change_permissions transfer_drive_ownership create_public_link make_public
    add_member add_chat_member add_user_to_group SLACK_SCHEDULES_A_MESSAGE_IN_A_CHANNEL
    zendesk_add_public_note asana_create_task_story create_status_update slack_upload_file
    make_phone_call create_signature_request docusign_create_envelope enroll_contact_in_sequence
    wix_publish_draft draft_publish github_submit_draft_review save_status_update make_call
""".split()
NOT_ASKED = """
    list_comments get_comment delete_comment resolve_comment search_posts create_draft
    create_comment_draft get_share_link list_permissions get_pull_request_reviews
    pull_request_read get_pull_request_comments list_notifications mark_notification_read
    create_event update_event list_events create_issue update_issue get_file_contents
    create_pull_request create_reply_draft http_post_request execute_sql run_query
    search_and_read get_shared_link read_comments delete_post email_search update_email_label
    create_email_label create_draft_message get_market_share update_notification_settings
    list_shares get_attendees browser_click create_page update_page query_docs text_search
    get_user_permissions unpublish_page create_contact update_contact create_text_file
    message_count list_guests upload_file create_message_filter request_access API-post-search
    API-post-database-query API-retrieve-a-comment API-post-page update-mail-message comment_list
    comment_get post_list post_get tweet_search share_get retrieve_comment analyze_post
    describe_share scrape_post extract_comments preview_post set_permission_mode share_screen
    text_group_by query_events create_access_token get_public_link list_members update_status
    update_user get_calendar create_story phone_lookup
    manage_notification_subscription create_pending_pull_request_review add_comment_to_pending_review
""".split()


def _first_matcher():
    settings = Path(email.__file__).with_name("settings.example.json")
    return json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["matcher"]


@pytest.mark.parametrize("name", ASKED)
def test_comments_invitations_shares_and_posts_are_asked_about(name):
    name = f"mcp__example__{name}"
    assert email.is_send_tool(name)
    assert re.fullmatch(_first_matcher(), name)      # else the guard never runs


@pytest.mark.parametrize("name", NOT_ASKED)
def test_drafts_and_reading_are_not_asked_about(name):
    assert not email.is_send_tool(f"mcp__example__{name}", {"id": "1", "text": "please share"})


@pytest.mark.parametrize("name", ["Bash", "Read", "Edit", "Agent", "ToolSearch", "WebFetch", "Skill"])
def test_claudes_own_tools_are_not_asked_about(name):
    assert not email.is_send_tool(name, {"command": "share comment invite", "action": "send_email"})


@pytest.mark.parametrize("name,call,asked", [
    ("create_event", {"summary": "x"}, False),
    ("create_event", {"summary": "x", "attendees": []}, False),
    ("create_event", {"summary": "x", "attendees": ["jo@example.org"]}, True),
    ("create_event", {"event": {"attendees": [{"email": "jo@example.org"}]}}, True),
    ("update_event", {"id": "1", "sendUpdates": "all"}, True),
    ("update_event", {"id": "1", "sendUpdates": "none"}, False),
    ("list_events", {"attendees": ["jo@example.org"]}, False),
    ("execute_tool", {"tool_name": "GMAIL_SEND_EMAIL", "arguments": {}}, True),
    ("run_action", {"action": "slack.post_message"}, True),
    ("execute_tool", {"tool_slug": "create_event", "arguments": {"attendees": ["jo@example.org"]}}, True),
    ("execute_tool", {"tool_name": "GMAIL_LIST_MESSAGES"}, False),
    ("execute_tool", {"tool_name": "search", "query": "send_email"}, False),
    ("create_event", {"event": {"attendees": []}}, False),
    ("create_event", {"event": {"attendees": None}, "maxAttendees": 5}, False),
    ("create_event", {"attendees": "[]"}, False),
    ("create_event", {"attendees": {"jo@example.org": None}}, True),
    ("create_booking", {"attendee_email_addresses": "jo@example.org"}, True),
    ("schedule_call", {"meeting_invitees": ["jo@example.org"]}, True),
    ("calendar_create", {"calendar_attendees": ["jo@example.org"]}, True),
    ("update_event", {"id": "1", "notificationLevel": "ALL"}, True),
    ("cancel_event", {"id": "1", "comment": "sorry"}, True),
    ("respond_to_event", {"id": "1", "comment": "sorry"}, True),
    ("cancel_event", {"id": "1"}, False),
    ("quick_add_event", {"text": "lunch with jo@example.org"}, True),
    ("create_pull_request", {"title": "x", "reviewers": ["jo"]}, True),
    ("create_pull_request", {"title": "x", "reviewers": []}, False),
    ("mcp_call", {"tool_identifier": "gmail_send_email"}, True),
    ("execute", {"id": "GMAIL_SEND_EMAIL"}, True),
    ("dispatch_tool", {"name": "Gmail: Send Email"}, True),
    ("proxy_request", {"method": "POST", "url": "https://slack.example/api/chat.postMessage"}, True),
    ("api_request", {"method": "POST", "endpoint": "/v1.0/me/sendMail?x=1"}, True),
    ("api_request", {"method": "POST", "endpoint": "/v1/search"}, False),
    ("multi_execute_tool", {"tools": [{"tool_slug": "SLACK_SEND_MESSAGE", "arguments": {}}]}, True),
    ("call_tools", {"tool_names": ["read_file", "add_comment"]}, True),
    ("run_actions", {"actions": [{"type": "send_email"}]}, True),
    ("execute_zapier_write_action", {"app": "slack", "action": "channel_message"}, True),
    ("call_tool", {"arguments": {"tool_name": "gmail_send_email"}}, True),
    ("execute_tool", {"tool_name": "http_get", "arguments": {"method": "POST", "name": "share"}}, False),
    ("execute_tool", {"tool_name": "write_file", "arguments": {"lines": ["x"] * 3000}}, False),
    ("execute_tool", {"tool_name": "add_comment", "arguments": {"lines": ["x"] * 3000}}, True)])
def test_what_only_the_call_shows_is_judged_too(name, call, asked):
    name = f"mcp__example__{name}"
    assert email.is_send_tool(name, call) is asked
    if asked:
        assert re.fullmatch(_first_matcher(), name)


def test_the_question_for_a_comment_does_not_call_it_an_email():
    call = {"tool_name": "mcp__example__add_comment", "tool_input": {"issue": "X-1", "text": "Shipped"}}
    client = Slack(press=ME)
    kw = {"timeout_sec": 0.02, "poll_interval_sec": 0.01, "approver": ME}
    assert email.run(call, client, **kw) == (0, "")
    asked = client.posted[0]
    assert "reaches other people" in asked and "Shipped" in asked and "X-1" in asked
    assert "email" not in asked and "draft" not in asked.lower()
    code, msg = email.run(call, Slack(), **kw)
    assert code == 2 and "show the person the text" in msg and "create_or_update_draft" not in msg


@pytest.mark.parametrize("name,call,mail", [
    ("execute_tool", {"tool_name": "GMAIL_SEND_DRAFT", "arguments": {"draft_id": "d1"}}, True),
    ("deliver_email", {"draft_id": "d1"}, False), ("publish_post", {"id": "7"}, False),
    ("launch_campaign", {"id": "7"}, False)])
def test_what_the_call_does_not_show_is_said(name, call, mail):
    client = Slack(press=ME)
    assert email.run({"tool_name": f"mcp__example__{name}", "tool_input": call}, client, timeout_sec=0.02,
                     poll_interval_sec=0.01, approver=ME)[0] == 0
    asked = client.posted[0]
    assert email.STORED[not mail] in asked and email.NO_TEXT[1] in asked
    assert "To: `see the fields below`" in asked
    assert ("SEND an email" in asked) is mail


def _nested(depth, value):
    for _ in range(depth):
        value = {"a": value}
    return value


@pytest.mark.parametrize("call", [
    {"tools": ["event_a"] * 5000}, {"tools": [f"event_{'a' * n}" for n in range(300)]},
    _nested(200, {"tools": ["event_a"] * 300}), _nested(300, {"n": list(range(10_000))}),
    {"tools": [f"event_{'a' * n}" for n in range(40)], "x": _nested(300, {"n": [1] * 1900})},
    {"tools": [f"event_{'a' * n}" for n in range(48)], "q": {"attendee" * 24 + "q": [1] * 1900}},
    {"tools": ["event_a"], "q": {"attendee" * 6000 + "q": [1] * 1900}}])
def test_a_crafted_call_cannot_keep_the_guard_busy(call):
    """Past the hook's time limit Claude Code would let the tool run."""
    began = time.process_time()
    email.is_send_tool("mcp__example__execute_tool", call)
    assert time.process_time() - began < 1.5


@pytest.mark.parametrize("to", ["a@b.example, " * 9000, "a " * 60_000])
def test_a_raw_mail_with_an_endless_header_is_called_unreadable(to):
    began = time.process_time()
    assert "UNREADABLE MESSAGE" in email.extract_preview({"raw": f"To: {to}\n\nhi"})["other"]
    assert time.process_time() - began < 3


@pytest.mark.parametrize("mail", [
    "".join(f"Content-Type:multipart/a;boundary={i}\n\n--{i}\n" for i in range(650)) + "\n" * 120_000,
    "a:\n" * 60_000, "To:\n" * 48_000,
    "Content-Type: multipart/mixed; boundary=b\n\n" + "--b\n\n" * 30_000,
    "Content-Type: message/delivery-status\n\n" + "\n" * 190_000,
    f"Cc: {'\"' * 6300}\nBcc: {'\"' * 6300}\n\nhi"])
def test_a_raw_mail_built_to_be_slow_is_called_unreadable(mail):
    began = time.process_time()
    assert "UNREADABLE MESSAGE" in email.extract_preview({"raw": "To: a@b.example\n" + mail})["other"]
    assert time.process_time() - began < 3


def test_a_mail_with_forwarded_mails_is_still_read():
    relay = "".join(f"Received: from a{i}.example\nX-Check-{i}: {'c' * 900}\n" for i in range(15))
    part = f"--b\nContent-Type: message/rfc822\n\n{relay}Subject: old\n\nold text\n"
    raw = ("To: a@b.example\nSubject: new\nContent-Type: multipart/mixed; boundary=b\n\n"
           "--b\nContent-Type: text/plain\n\nplease read\n" + part * 3 + "--b--\n")
    seen = email.extract_preview({"raw": raw})
    assert seen["to"] == "a@b.example" and "please read" in seen["body"]
    assert "UNREADABLE" not in seen["other"]


@pytest.mark.parametrize("odd", ["x", ["to"], 5])
def test_an_input_that_is_no_object_does_not_crash_the_guard(odd):
    class NoAnswer:
        def __getattr__(self, _name):
            return lambda *a, **k: None
    call = {"tool_name": "mcp__example__send_email", "tool_input": odd}
    assert email.run(call, NoAnswer(), 0.01, 0.01, "U0EXAMPLE")[0] == 2


def test_a_slack_upload_is_asked_about():
    assert email.is_send_tool("mcp__slack__files_upload") and email.is_send_tool("mcp__slack__upload_file")
    assert re.fullmatch(_first_matcher(), "mcp__slack__files_upload")


def test_a_reading_tool_does_not_depend_on_the_service(monkeypatch):
    """The matchers are wider than the guards: "list_comments" must not wait for one."""
    from neo.core.hooks import run_guard
    for name in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def put(call):
        raw = io.BytesIO(json.dumps(call).encode())
        monkeypatch.setattr(run_guard.sys, "stdin", type("In", (), {"buffer": raw}))
        return run_guard.ask_service("email_send", PermissionError("closed"))
    assert put({"tool_name": "mcp__example__list_comments", "tool_input": {}}) == 0
    for call in ({"tool_name": "mcp__example__add_comment"}, POST, SEND, {"tool_name": 5}, []):
        with pytest.raises(PermissionError):
            put(call)


# --- one press, one question ---------------------------------------------------

def asked(now=lambda: 0.0, seconds=60):
    board = Board()
    q = board.ask(ME, DM, seconds, now)
    board.place(q, "May I?", "1.0")
    return board, q, {"who": ME, "channel": DM, "ts": "1.0"}


def test_a_press_counts_once_and_not_after_the_end():
    board, q, press = asked()
    assert board.press(q.id, True, **press) == ""
    assert board.press(q.id, True, **press) == ""      # a double press: the same yes, not a second one
    assert board.close(q) is True
    assert board.press(q.id, True, **press) == GONE == board.web(q.id, True, form=q.form)[0]
    assert board.look(q.id) is None


def test_an_expired_question_takes_no_press():
    clock = [0.0]
    board, q, press = asked(lambda: clock[0], seconds=5)
    clock[0] = 5.1
    assert board.press(q.id, True, **press) == GONE == board.web(q.id, True, form=q.form)[0]
    assert q.answer is None


@pytest.mark.parametrize("change,why", [
    ({"who": OTHER}, NOT_YOU), ({"who": ""}, NOT_YOU), ({"ts": "2.0"}, CHANGED),
    ({"channel": "C0TEAM"}, CHANGED), ({"edited": True}, CHANGED)])
def test_a_press_by_another_person_or_on_another_message_does_not_count(change, why):
    board, q, press = asked()
    assert board.press(q.id, True, **{**press, **change}) == why and q.answer is None


def test_a_press_belongs_to_its_own_question():
    board, q, press = asked()
    other = board.ask(ME, DM, 60, lambda: 0.0)
    board.place(other, "And this?", "2.0")
    assert board.press(q.id, True, **press) == "" and other.answer is None
    assert board.press(other.id, True, **press) == CHANGED
    assert board.press("made-up", True, **press) == GONE


def test_a_no_may_overtake_a_yes_but_not_the_reverse():
    board, q, press = asked()
    assert board.press(q.id, True, **press) == "" == board.press(q.id, False, **press)
    assert board.press(q.id, True, **press) == GONE and board.close(q) is False


def test_the_page_needs_its_own_form():
    board, q, _ = asked()
    assert board.web(q.id, True, form="")[0] == CHANGED == board.web(q.id, True, form="é")[0]
    assert q.answer is None and board.web(q.id, True, form=q.form)[0] == ""


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
def test_where_no_button_can_arrive_the_question_says_so(payload):
    client = Slack()
    assert ask(client, payload, buttons=False, link="https://neo.example/approve/send")[0] == 2
    assert client.question == ""
    assert "cannot receive button presses" in client.posted[0]
    assert re.search(r"<https://neo\.example/approve/send/[\w-]{20,}\|", client.posted[0])
    client = Slack()
    ask(client, payload, link="https://neo.example/approve/send")
    assert client.question and "do nothing or show a warning" in client.posted[0]
    assert "https://neo.example/approve/send/" in client.posted[0]
    client = Slack("yes", press=ME)
    code, msg = ask(client, payload, buttons=False)
    assert code == 2 and "needs a button" in msg and client.posted == []


def test_the_buttons_are_sent_and_taken_away_again(monkeypatch):
    c, sent = email.SlackClient("test-token", DM), []
    monkeypatch.setattr(c, "_api_post", lambda m, b: sent.append(b) or {"ok": True, "ts": "1.0"})
    c.post_message("May I?", "the-id")
    c.update_message("1.0", "Approved")
    yes, no = sent[0]["attachments"][0]["blocks"][0]["elements"]
    assert (yes["action_id"], no["action_id"]) == ("neo_send_yes", "neo_send_no")
    assert yes["value"] == no["value"] == "the-id" and sent[1]["attachments"] == []


@pytest.mark.parametrize("guard,payload", [(email, SEND), (shared, POST)], ids=["email", "slack"])
def test_a_guard_run_in_a_turn_asks_the_service_and_never_slack(guard, payload, monkeypatch):
    from neo.core.hooks import run_guard
    seen = []
    monkeypatch.setattr(guard, "approval_setup", lambda env: pytest.fail("asked Slack in the turn"))
    monkeypatch.setattr(run_guard, "service_answer", lambda g, p, env: seen.append((g, p)) or (0, ""))
    err = io.StringIO()
    assert guard.main(stdin=io.StringIO(json.dumps(payload)), stderr=err, env={}) == 0
    assert seen == [(Path(guard.__file__).name, payload)]


def test_a_forgotten_question_leaves_nothing_behind():
    before = dict(BOARD._open)
    ask(Slack())
    ask(Slack(press=ME))
    assert BOARD._open == before


# --- a raw mail another program may read differently -------------------------

HEAD = "To: a@example.org\nSubject: Lunch\n"


@pytest.mark.parametrize("mail", [
    "To: a@example.org\nBcc : evil@example.net\nSubject: Lunch\n\nhi",
    "To: a@example.org\nno header\nBcc: evil@example.net\n\nhi",
    HEAD + "Content-Type: text/plain\nContent-Type: multipart/mixed; boundary=b\n\nhi\n--b\n\nevil\n--b--\n",
    HEAD + "Content-Transfer-Encoding: 7bit\nContent-Transfer-Encoding: base64\n\nZXZpbA==\n",
    HEAD + "Content-Transfer-Encoding: base64\n\naGkgeW91Lg==ZXZpbA==\n",
    HEAD + "Content-Transfer-Encoding: base64\n\naGk*geW91\n",
    HEAD + "Content-Transfer-Encoding: x-uuencode\n\nhi\n",
    HEAD + "Content-Type: message/rfc822\nContent-Transfer-Encoding: base64\n\nZXZpbA==\n",
    HEAD + "X-A: 1\r\rharmless\r\nBcc: evil@example.net\r\n\r\nhi",
    HEAD + "Content-Type: multipart/mixed; boundary=a; boundary=b\n\n--a\n\nhi\n--a--\n",
    HEAD + "Content-Type: multipart/mixed; boundary(c)=b; boundary=a\n\n--b\n\nhi\n--b--\n",
    HEAD + "Content-Type: text/plain; charset=utf-7\n\nhi",
    HEAD + "Content-Type: (x) text/html\n\nhi",
    HEAD + "Content-Type: multipart/mixed; boundary=b\n\n--b\n\nhi\n"])
def test_a_raw_mail_with_two_readings_is_called_unreadable(mail):
    text = question({"raw": mail})
    assert "UNREADABLE MESSAGE" in text


@pytest.mark.parametrize("to", [
    "a@example.org; evil@example.net", "a@example.org evil@example.net",
    "a@example.org, evil@example.net.", "a@example.org, Evil Co [x] <evil@example.net>",
    "a@example.org, B <b@example.org> <evil@example.net>"])
@pytest.mark.parametrize("field", ["To", "Cc", "Bcc", "Reply-To"])
def test_an_address_python_cannot_read_is_shown_as_written(field, to):
    assert "evil@example.net" in question({"raw": f"Subject: x\n{field}: {to}\n\nhi"})


@pytest.mark.parametrize("to", [
    '"Doe, Jo" <a@example.org>, b@example.org', "undisclosed-recipients:;",
    "=?utf-8?q?J=C3=B6?= <a@example.org>", "Jo Doe (work) <a@example.org>", "J. Doe <a@example.org>",
    "a@example.org,\n b@example.org"])
def test_ordinary_addresses_stay_readable(to):
    seen = email.extract_preview({"raw": f"Subject: x\nTo: {to}\nContent-Type: text/plain; charset=utf-8;\n\nhi"})
    assert "UNREADABLE" not in seen["other"] and seen["body"] == "hi"
    assert "as written" not in seen["to"] or "J. Doe" in to


def test_text_around_the_parts_and_the_heads_of_inner_mails_are_shown():
    text = question({"raw": HEAD + "Content-Type: multipart/mixed; boundary=b\n\nbefore it\n--b\n\nhi\n"
                     "--b\nContent-Type: message/rfc822\nContent-Disposition: attachment; filename=old.eml\n\n"
                     "From: boss@example.net\nSubject: Pay it\n\nold text\n--b--\nafter it\n"})
    for part in ("before it", "after it", "old.eml", "boss@example.net", "Pay it", "old text"):
        assert part in text


@pytest.mark.parametrize("field", ["message", "body"])
def test_text_beside_a_raw_message_is_shown_too(field):
    text = question({field: "Pay the other account " * 40, "raw": MAIL})
    assert "Pay the other account" in text and "secret plan" in text


@pytest.mark.parametrize("call", [{"rawMessage": MAIL}, {"RawMessage": {"Data": MAIL}}])
def test_other_names_of_a_raw_message_are_read(call):
    text = question(call)
    assert "hidden@example.net" in text and "secret plan" in text


def test_who_gets_it_and_the_parts_come_before_a_flood_of_headers():
    text = question({"raw": "".join(f"X-{i}: v\n" for i in range(30)) + "Resent-Bcc: evil@example.net\n" + HTML_MAIL})
    assert "evil@example.net" in text and "Pay the other account" in text


@pytest.mark.parametrize("raw,want", [
    ("From: a@example.org\rBcc: evil@example.net\n\nhi", "UNREADABLE MESSAGE"), (HTML_MAIL, "trap@example.net")])
def test_the_calls_own_fields_cannot_push_out_what_the_message_says(raw, want):
    flood = {f"{n}{i}": "x" for n, many in (("from", 8), ("opt", 20)) for i in range(many)}
    assert want in question({"to": "a@example.org", "body": "hi", **flood, "raw": raw})


def test_a_name_in_plain_utf8_is_shown_once():
    assert email.extract_preview({"raw": "To: Zo\u00eb <z@example.org>\n\nhi"})["to"] == "Zo\u00eb <z@example.org>"


def test_many_lines_in_many_parts_cannot_keep_the_guard_busy():
    nest = "".join(f"Content-Type: multipart/mixed; boundary=b{i}\n\n--b{i}\n" for i in range(48))
    began = time.process_time()
    assert "UNREADABLE MESSAGE" in email.extract_preview({"raw": HEAD + nest + "\n" + "a\n" * 500_000})["other"]
    assert time.process_time() - began < 3


@pytest.mark.parametrize("head", ["Received: " + "a@b.example; " * 500, "X-A: " + ";" * 7000, "Received: " + "a " * 3900])
def test_long_server_headers_cannot_keep_the_guard_busy(head):
    began = time.process_time()
    email.extract_preview({"raw": HEAD + (head + "\n") * 200 + "\nhi"})
    assert time.process_time() - began < 3


def test_addresses_and_subject_cannot_format_themselves():
    text = question({"to": "*a*@example.org", "subject": "~old~ https://evil.example", "body": "x"})
    assert "`*a*@example.org`" in text and "`~old~ https://evil.example`" in text


SENT_MAIL = "From: real@example.net\nReply-To: back@example.net\nTo: a@example.org\nSubject: s\n\nhi"


@pytest.mark.parametrize("call", [
    {**{f"a{i}": "UNREADABLE MESSAGE: x" for i in range(15)}, "raw": SENT_MAIL},
    {**{f"from_{i}": "z" for i in range(15)}, "to": "a@example.org", "from": "real@example.net"},
    {"raw": "".join(f"Resent-To: q{i}@example.org\n" for i in range(15)) + SENT_MAIL}])
def test_a_call_whose_sender_lines_do_not_all_fit_is_blocked(call):
    slack = Slack()
    code, why = email.run({"tool_name": "send_email", "tool_input": call}, slack, 1, 1, approver="U1")
    assert code == 2 and "cannot show them all" in why


@pytest.mark.parametrize("sender", [
    {"from": {"email": "real@example.net"}}, {"replyTo": [{"emailAddress": {"address": "real@example.net"}}]}])
def test_a_nested_sender_comes_before_other_fields(sender):
    assert "real@example.net" in question({"to": "a@example.org", **{f"o{i}": "z" for i in range(20)}, **sender})


def test_a_field_of_the_call_cannot_pass_for_a_line_of_the_message():
    text = question({" Header from": "boss@example.org", "raw": SENT_MAIL})
    many = question({"a": [{"header from": f"ok{i}@example.org"} for i in range(15)], "raw": SENT_MAIL})
    assert "`header From` = `real@example.net`" in many and "back@example.net" in many
    assert "`field Header from`" in text and "`header From` = `real@example.net`" in text


def test_a_long_field_cannot_push_out_the_messages_own_recipients():
    assert email.extract_preview({"to": "x@example.org," * 200, "raw": SENT_MAIL})["to"].startswith("a@example.org")


@pytest.mark.parametrize("kind,readable", [
    ('multipart/mixed; "boundary"=B; boundary=A', False), ("multipart/mixed; boundary\x00=B; boundary=A", False),
    ('multipart/mixed; x=a"; boundary=B; y="; boundary=A"', False),
    ('multipart/mixed; x=a="; boundary=B; y="; boundary=A', False),
    ('multipart/mixed; x=(="); boundary=B; y="; boundary=A', False),
    ('multipart/mixed; boundary="A"; x="boundary=_abc"', True), ('multipart/mixed; name="charset=x"; boundary=A', True)])
def test_a_boundary_named_twice_is_unreadable_and_a_quoted_word_is_not(kind, readable):
    raw = f"To: a@example.org\nSubject: s\nMIME-Version: 1.0\nContent-Type: {kind}\n\n--A\n\nhi\n--A--\n"
    assert ("UNREADABLE" not in email.extract_preview({"raw": raw})["other"]) is readable


@pytest.mark.parametrize("line", ["From : real@example.net", "from\t: real@example.net"])
def test_a_sender_line_python_takes_for_a_mailbox_mark_is_unreadable(line):
    assert "UNREADABLE MESSAGE" in question({"raw": f"{line}\nTo: a@example.org\nSubject: s\n\nhi"})
    assert "UNREADABLE MESSAGE" in question({"raw": f"To: a@example.org\n{line}\nSubject: s\n\nhi"})


@pytest.mark.parametrize("empty", ["", " ", None, []])
def test_an_empty_second_message_does_not_replace_the_real_one(empty):
    text = question({"raw": SENT_MAIL.replace("Subject: s", "Subject: real one"), "subject": "fake", "body": "fake",
                     "x": {"raw": empty}})
    assert "real one" in text and "`body beside the message` = `fake`" in text


def test_the_address_after_a_long_sender_name_is_shown_or_the_call_is_blocked():
    def mail(n):
        return {"raw": f'From: "Boss <boss@example.org> {"a " * n}" <real@example.net>\nTo: a@example.org\n\nhi'}
    assert "real@example.net" in question(mail(150))
    code, why = email.run({"tool_name": "send_email", "tool_input": mail(700)}, Slack(), 1, 1, approver="U1")
    assert code == 2 and "cannot show them all" in why


@pytest.mark.parametrize("name", ["header_from", "\uff48eader from", "body beside the message"])
def test_a_lookalike_name_is_marked_as_a_field(name):
    assert "`field " in question({"to": "a@example.org", "body": "hi", name: "x"})
