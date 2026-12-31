"""A turn under its own Linux account may not read the settings file, so the Neo
service asks for it: ``run_guard.py`` -> ``POST /internal/turn/send-approval``.

The real hook script runs here against the real route on a loopback port; only
Slack is invented. Pinned: the person's press sends, everything else stops the
send, and no secret or reusable yes ever reaches the turn. The press comes in
over the two real routes of ``send_answer.py``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

from neo.core import internal_auth, send_questions
from neo.core import turn_principal as tp
from neo.core.hooks import pretooluse_email_send as email
from neo.web.routes import send_answer as A
from neo.web.routes import send_approval as R

HOOKS = Path(email.__file__).parent
ME, BOT, DM = "U0PERSON", "U0NEOBOT", "D0MINE"
TOKEN = "test-slack-token"
SEND = {"tool_name": "send_draft", "tool_input": {"to": "jordan@example.org", "body": "hi"}}
POST = {"tool_name": "slack_send_message", "tool_input": {"channel": "C0TEAM", "text": "hi"}}

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")


class FakeSlack:
    """``press``: the fields of a press Neo's Slack process passes on as soon
    as the question stands; what the service said to it lands in ``told``."""

    def __init__(self):
        self.posted, self.replies, self.reactions = [], [], []
        self.press, self.told, self.url, self.ids = None, [], "", []

    def post(self, _client, method, body):
        if method == "chat.postMessage":
            self.posted.append(body["text"])
            for a in body.get("attachments") or []:
                self.ids.append(a["blocks"][0]["elements"][0]["value"])
        return {"ok": True, "ts": "1.0"}

    def get(self, _client, method, qs):
        if self.press is not None and self.ids:
            press, self.press = self.press, None
            self.told.append(_press(self.url, {"question": self.ids[-1], **press}))
        return {"ok": True, "messages": self.replies, "message": {"reactions": self.reactions},
                "channel": {"is_im": True, "user": ME}}


def _press(url, fields, signed=True, **headers):
    data = json.dumps({"approve": True, "slack_user_id": ME, "channel": DM, "ts": "1.0",
                       "edited": False, **fields}).encode()
    path = "/internal/slack/send-answer"
    mark = {internal_auth.HEADER: internal_auth.sign(path, data)} if signed else {}
    req = urllib.request.Request(url + path, data=data,
                                 headers={"Content-Type": "application/json", **mark, **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def slack(monkeypatch, tmp_path):
    s = FakeSlack()
    monkeypatch.setattr(email.SlackClient, "_api_post", lambda c, m, b: s.post(c, m, b))
    monkeypatch.setattr(email.SlackClient, "_api_get", lambda c, m, q: s.get(c, m, q))
    monkeypatch.setattr(email, "_hook_bot_token", lambda env: env.get("SLACK_BOT_TOKEN", ""))
    monkeypatch.setattr(email, "_buttons_arrive", lambda token: token == TOKEN)
    monkeypatch.setattr(email, "_page", lambda approver: "")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setenv("SLACK_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("NEO_DM_CHANNEL", DM)
    monkeypatch.setenv("NEO_PRIMARY_USER", "harp@example.com")
    monkeypatch.setenv("NEO_SLACK_BOT_USER_ID", BOT)
    monkeypatch.setenv("APPROVAL_TIMEOUT_SEC", "1")
    monkeypatch.setenv("APPROVAL_POLL_INTERVAL_SEC", "0.5")
    monkeypatch.setenv("SHARE_JUDGMENT_RULES_PATH", str(tmp_path / "rules.md"))
    monkeypatch.delenv("ECHO_TURN_TOKEN_ENFORCE", raising=False)
    monkeypatch.delenv("NEO_TURN_TOKEN_ENFORCE", raising=False)
    R._waiting.clear()
    return s


class _Url(str):
    db = ""


@pytest.fixture
def service(slack):
    from neo.core.storage import Store
    app = FastAPI()
    app.state.store = Store(Path(tempfile.mktemp(suffix=".db")))
    R.register_router(app)
    A.register_router(app)

    @app.middleware("http")          # stands in for the signed session cookie
    async def session(request, call_next):
        who = request.headers.get("x-test-user")
        mark = {"_turn_token": True} if request.headers.get("x-test-turn") else {}
        request.scope["session"] = {"user": {"email": who, **mark}} if who else {}
        return await call_next(request)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    end = time.monotonic() + 20
    while not srv.started and time.monotonic() < end:
        time.sleep(0.02)
    slack.url = _Url(f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}")
    slack.url.db = app.state.store.db_path
    yield slack.url
    srv.should_exit = True
    t.join(10)


@pytest.fixture
def hook(tmp_path):
    settings = tmp_path / "neo.env"
    settings.write_text(f"SLACK_BOT_TOKEN={TOKEN}\n")
    settings.chmod(0)

    def run(url, payload=SEND, token=None, **env):
        guard = "email_send" if payload["tool_name"] == "send_draft" else "shared_post"
        return subprocess.run(
            [str(HOOKS / f"pretooluse_{guard}.sh")], input=json.dumps(payload), text=True,
            capture_output=True, timeout=60, cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NEO_ENV_FILE": str(settings),
                 "NEO_TURN_STORE_URL": f"{url}/internal/turn/store",
                 **({"NEO_TURN_TOKEN": token} if token else {}), **env})
    return run


KIM, KIM_DM = "U0KIM", "D0KIM"


@pytest.fixture
def two(service, slack, monkeypatch):
    """Kim is a member with a Slack account; harp is the primary user."""
    base, sent = slack.get, []
    slack.sent, slack.opened = sent, []
    slack.people = {"kim@example.com": {"id": KIM, "team_id": "T0", "profile": {"email": "kim@example.com"}}}
    who = {DM: ME, KIM_DM: KIM}

    def get(c, method, qs):
        q = dict(urllib.parse.parse_qsl(qs))
        if method == "auth.test":
            return {"ok": True, "team_id": "T0"}
        if method == "users.lookupByEmail":
            u = slack.people.get(q["email"])
            return {"ok": True, "user": u} if u else {"ok": False, "error": "users_not_found"}
        if method == "conversations.info":
            return {"ok": True, "channel": {"is_im": True, "user": who[q["channel"]]}}
        return base(c, method, qs)

    def post(c, method, body):
        if method == "conversations.open":
            slack.opened.append(body["users"])
            return {"ok": True, "channel": {"id": KIM_DM}}
        if method == "chat.postMessage":
            sent.append(body["channel"])
        return FakeSlack.post(slack, c, method, body)
    slack.get, slack.post = get, post
    from neo.core.storage import Store
    store = Store(Path(service.db))
    store.upsert_user("kim@example.com", "kim", "google")
    return store


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
@pytest.mark.parametrize("by, code", [(KIM, 0), (ME, 2)])
def test_a_members_turn_asks_that_member_only(payload, by, code, hook, service, slack, two):
    slack.press = {"slack_user_id": by, "channel": KIM_DM}
    r = hook(service, payload, tp.mint(42, "kim@example.com"))
    assert r.returncode == code, r.stderr
    assert slack.sent == [KIM_DM] and slack.opened == [KIM]


def test_the_primary_user_and_nobodys_turn_ask_the_primary(hook, service, slack, two):
    slack.press = {}
    assert hook(service, SEND, tp.mint(41, "harp@example.com")).returncode == 0
    slack.press = {}
    assert hook(service, SEND, tp.mint(41, None)).returncode == 0
    assert slack.sent == [DM, DM]


@pytest.mark.parametrize("why, says", [
    ("no account", "no Slack account"), ("guest", "no Slack account"), ("gone", "no Slack account"),
    ("other workspace", "no Slack account"), ("other address", "no Slack account"),
    ("scope", "missing_scope"), ("removed", "requester_removed"), ("no chat", "could not open")])
def test_a_member_who_cannot_be_asked_sends_nothing(why, says, hook, service, slack, two, monkeypatch):
    u = slack.people["kim@example.com"]
    if why == "no account":
        slack.people.clear()
    elif why == "guest":
        u["is_restricted"] = True
    elif why == "gone":
        u["deleted"] = True
    elif why == "other workspace":
        u["team_id"] = "T9"
    elif why == "other address":
        u["profile"] = {"email": "kim@example.org"}
    elif why == "removed":
        two.remove_user("kim@example.com")
    elif why in ("scope", "no chat"):
        want = "users.lookupByEmail" if why == "scope" else "conversations.open"
        for n in ("get", "post"):
            real = getattr(slack, n)
            setattr(slack, n, lambda c, m, x, real=real: (
                {"ok": False, "error": "missing_scope"} if m == want else real(c, m, x)))
    slack.replies = [{"ts": "2.0", "user": p, "text": "yes"} for p in (KIM, ME)]
    slack.press = {"slack_user_id": KIM, "channel": KIM_DM}
    r = hook(service, SEND, tp.mint(42, "kim@example.com"))
    assert r.returncode == 2 and says in r.stderr and slack.posted == []


def test_a_members_turn_under_neos_own_account_asks_the_member_too(service, slack, two, tmp_path):
    """Its guard could ask with the settings it can read; it asks the service."""
    settings = tmp_path / "own.env"
    settings.write_text(f"SLACK_BOT_TOKEN={TOKEN}\nNEO_DM_CHANNEL={DM}\nNEO_SLACK_PRIMARY_USER_ID={ME}\n"
                        "VULCAN_SESSION_SECRET=test-secret-not-prod\n")
    slack.press = {"slack_user_id": KIM, "channel": KIM_DM}
    r = subprocess.run(
        [str(HOOKS / "pretooluse_email_send.sh")], input=json.dumps(SEND), text=True,
        capture_output=True, timeout=60, cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NEO_ENV_FILE": str(settings),
             "NEO_TURN_TOKEN": tp.mint(42, "kim@example.com"),
             "NEO_TURN_STORE_URL": f"{service}/internal/turn/store"})
    assert r.returncode == 0, r.stderr
    assert slack.sent == [KIM_DM]


def test_an_alias_finds_the_same_person(hook, service, slack, two):
    two.add_alias("k.im@example.com", "kim@example.com", source="self-link")
    slack.people = {"k.im@example.com": {**slack.people["kim@example.com"],
                                         "profile": {"email": "k.im@example.com"}}}
    slack.press = {"slack_user_id": KIM, "channel": KIM_DM}
    assert hook(service, SEND, tp.mint(42, "k.im@example.com")).returncode == 0


def test_a_members_answer_teaches_no_rule_for_everybody(hook, service, slack, two, tmp_path):
    rules = tmp_path / "rules.md"
    rules.write_text("## Always refuse\n\n- payroll numbers\n")
    for yes in (False, True):
        slack.press = {"slack_user_id": KIM, "channel": KIM_DM, "approve": yes}
        r = hook(service, POST, tp.mint(42, "kim@example.com"))
        assert r.returncode == (0 if yes else 2), r.stderr
    assert rules.read_text() == "## Always refuse\n\n- payroll numbers\n" and len(slack.sent) == 2


def _post(url, body, token=None, **headers):
    req = urllib.request.Request(
        url + "/internal/turn/send-approval", data=body if isinstance(body, bytes) else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **({tp.HEADER: token} if token else {}), **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
def test_the_persons_press_sends(payload, hook, service, slack):
    slack.press = {}
    r = hook(service, payload, tp.mint(41, "harp@example.com"))
    assert (r.returncode, r.stderr) == (0, "")
    assert len(slack.posted) == 1 and "task 41 (harp@example.com)" in slack.posted[0]


@pytest.mark.parametrize("payload", [SEND, POST], ids=["email", "slack"])
@pytest.mark.parametrize("reply", [
    None, {"user": ME, "text": "yes"}, {"user": ME, "text": "yes, send it"},
    {"user": ME, "text": "never send this"}, {"user": ME, "text": "no"},
    {"user": BOT, "text": "yes"}, {"user": "U0OTHER", "text": "yes"}])
def test_anything_else_stops_it(payload, reply, hook, service, slack):
    slack.replies = [{"ts": "2.0", **reply}] if reply else []
    r = hook(service, payload, tp.mint(41, "harp@example.com"))
    assert r.returncode == 2 and "blocked" in r.stderr
    assert TOKEN not in r.stderr + r.stdout and len(slack.posted) == 1


def test_a_yes_is_good_for_one_call(hook, service, slack):
    token = tp.mint(41, "harp@example.com")
    slack.press = {}
    assert hook(service, SEND, token).returncode == 0
    assert hook(service, SEND, token).returncode == 2
    assert len(slack.posted) == 2


def test_the_answer_carries_nothing_but_the_answer(service, slack):
    slack.press = {}
    code, out = _post(service, {"guard": "pretooluse_email_send.py", "payload": SEND},
                      tp.mint(41, "harp@example.com"))
    assert code == 200 and out == {"ok": True, "decision": "allow", "message": ""}


@pytest.mark.parametrize("why", ["none", "forged", "expired"])
def test_no_valid_turn_no_question(why, hook, service, slack):
    good = tp.mint(41, "harp@example.com")
    token = {"none": None, "forged": good[:-4] + "0000",
             "expired": tp.mint(41, "harp@example.com", now=time.time() - 7 * 3600)}[why]
    slack.press = {}
    r = hook(service, SEND, token)
    assert r.returncode == 2 and slack.posted == []
    assert {"none": "no turn token", "forged": "turn_token_invalid", "expired": "expired"}[why] in r.stderr


def test_a_relaxed_token_setting_does_not_open_it(service, slack, monkeypatch):
    monkeypatch.setenv("NEO_TURN_TOKEN_ENFORCE", "0")
    code, _ = _post(service, {"guard": "pretooluse_email_send.py", "payload": SEND})
    assert code == 403 and slack.posted == []


def test_only_this_machine_may_ask(service, slack):
    code, out = _post(service, {"guard": "pretooluse_email_send.py", "payload": SEND},
                      tp.mint(41, "harp@example.com"), **{"X-Forwarded-For": "203.0.113.9"})
    assert (code, out["error"]) == (403, "loopback_only")


@pytest.mark.parametrize("body", [
    b"", b"[]", b"{}", {"guard": "x.py", "payload": SEND}, {"guard": "pretooluse_email_send.py"},
    {"guard": "pretooluse_email_send.py", "payload": {}},
    {"guard": "pretooluse_email_send.py", "payload": {"tool_name": 1}}])
def test_a_call_it_cannot_read_is_refused(body, service, slack):
    assert _post(service, body, tp.mint(41, "harp@example.com"))[0] == 400
    assert slack.posted == []


def test_one_question_per_task_and_few_in_all(service, slack, monkeypatch):
    monkeypatch.setenv("APPROVAL_TIMEOUT_SEC", "3")
    codes = {}

    def go(n, task):
        codes[n] = _post(service, {"guard": "pretooluse_email_send.py", "payload": SEND},
                         tp.mint(task, "harp@example.com"))[0]
    first = threading.Thread(target=go, args=("first", 41))
    first.start()
    end = time.monotonic() + 10
    while not slack.posted and time.monotonic() < end:
        time.sleep(0.02)
    go("same task", 41)
    assert codes["same task"] == 429 and len(slack.posted) == 1
    first.join(20)
    assert codes["first"] == 200 and not R._waiting


def test_a_guard_that_breaks_stops_the_send(hook, service, slack, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setitem(R.GUARDS, "pretooluse_email_send.py", (email.is_send_tool, boom))
    r = hook(service, SEND, tp.mint(41, "harp@example.com"))
    assert r.returncode == 2 and "approval_failed" in r.stderr and not R._waiting


def test_a_service_that_is_down_stops_the_send(hook, slack):
    r = hook("http://127.0.0.1:9", SEND, tp.mint(41, "harp@example.com"))
    assert r.returncode == 2 and "did not answer" in r.stderr


@pytest.mark.parametrize("answer", [
    b"", b"allow", b'{"decision": "allow"}', b'{"ok": true}', b'{"ok": true, "decision": "ALLOW"}',
    b'["allow"]', b'{"ok": 1, "decision": "allow"}'])
def test_only_an_exact_allow_sends(answer, hook, slack):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = hook(f"http://127.0.0.1:{srv.server_port}", SEND, tp.mint(41, "harp@example.com"))
    finally:
        srv.shutdown()
    assert r.returncode == 2 and r.stderr.strip()


def test_the_token_goes_to_this_machine_only(monkeypatch):
    from neo.core.hooks import run_guard
    monkeypatch.setenv("NEO_TURN_STORE_URL", "http://198.51.100.7:80/internal/turn/store")
    monkeypatch.setenv("VULCAN_PORT", "8555")
    assert run_guard.service_url() == "http://127.0.0.1:8555/internal/turn/send-approval"


def test_the_app_has_the_route():
    src = (Path(R.__file__).parents[1] / "app.py").read_text()
    assert "register_send_approval_router(app)" in src


@pytest.mark.parametrize("how", ["alias", "not set"])
def test_the_owner_keeps_the_configured_chat(how, hook, service, slack, two, monkeypatch):
    two.upsert_user("harp@example.com", "harp", "google")
    if how == "alias":
        two.add_alias("h@example.org", "harp@example.com", source="self-link")
        monkeypatch.setenv("NEO_PRIMARY_USER", "h@example.org")
    else:
        monkeypatch.delenv("NEO_PRIMARY_USER")
        monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
        with two._conn() as c:
            c.execute("UPDATE users SET is_primary = 1 WHERE email = 'harp@example.com'")
            c.execute("UPDATE users SET is_primary = 0 WHERE email = 'kim@example.com'")
    slack.press = {}
    assert hook(service, SEND, tp.mint(41, "harp@example.com")).returncode == 0
    slack.press = {"slack_user_id": KIM, "channel": KIM_DM}
    assert hook(service, SEND, tp.mint(42, "kim@example.com")).returncode == 0
    assert slack.sent == [DM, KIM_DM]


def test_one_member_cannot_use_up_what_the_others_need(hook, service, slack, monkeypatch):
    monkeypatch.setattr(R, "_waiting",
                        {n: "kim@example.com" for n in range(100, 100 + R.MAX_WAITING_EACH)})
    r = hook(service, SEND, tp.mint(42, "kim@example.com"))
    assert r.returncode == 2 and "already waiting" in r.stderr
    slack.press = {}
    assert hook(service, SEND, tp.mint(41, "harp@example.com")).returncode == 0


@pytest.mark.parametrize("call,asked", [
    ({"attendees": ["jo@example.org"]}, True), ({"summary": "x"}, False)])
def test_the_service_judges_the_call_and_not_only_the_name(call, asked, service, slack):
    code, got = _post(service, {"guard": "pretooluse_email_send.py", "payload": {
        "tool_name": "mcp__example__create_event", "tool_input": call}}, tp.mint(41, "harp@example.com"))
    assert code == 200 and got["decision"] == ("block" if asked else "allow")
    assert len(slack.posted) == asked


# --- the press ----------------------------------------------------------------

def _ask(service, payload=SEND, task=41):
    """Put a question in the background: a dict that gets its (status, answer)."""
    out = {}
    def go():
        out["got"] = _post(service, {"guard": "pretooluse_email_send.py", "payload": payload},
                           tp.mint(task, "harp@example.com"))
    out["thread"] = threading.Thread(target=go)
    out["thread"].start()
    return out


def _wait(test):
    end = time.monotonic() + 10
    while not test() and time.monotonic() < end:
        time.sleep(0.02)
    assert test()


def _decision(out):
    out["thread"].join(20)
    return out["got"][1].get("decision")


@pytest.mark.parametrize("fields,why", [
    ({"slack_user_id": "U0OTHER"}, send_questions.NOT_YOU), ({"slack_user_id": ""}, send_questions.NOT_YOU),
    ({"slack_user_id": BOT}, send_questions.NOT_YOU),
    ({"channel": "C0TEAM"}, send_questions.CHANGED), ({"ts": "9.0"}, send_questions.CHANGED),
    ({"edited": True}, send_questions.CHANGED), ({"edited": None}, send_questions.CHANGED),
    ({"question": "made-up"}, send_questions.GONE)])
def test_a_press_that_is_not_the_persons_on_this_question(fields, why, hook, service, slack):
    slack.press = fields
    r = hook(service, SEND, tp.mint(41, "harp@example.com"))
    assert r.returncode == 2 and slack.told == [(200, {"ok": False, "detail": why})]


@pytest.mark.parametrize("approve", [False, None, "true", 1])
def test_only_an_exact_yes_is_a_yes(approve, hook, service, slack):
    slack.press = {"approve": approve}
    assert hook(service, SEND, tp.mint(41, "harp@example.com")).returncode == 2
    assert slack.told[0][1]["ok"] is True


def test_an_unsigned_press_is_refused(service, slack, monkeypatch):
    monkeypatch.setenv("APPROVAL_TIMEOUT_SEC", "3")
    out = _ask(service)
    _wait(lambda: slack.ids)
    turn = {tp.HEADER: tp.mint(41, "harp@example.com")}
    assert _press(service, {"question": slack.ids[0]}, signed=False)[0] == 403
    assert _press(service, {"question": slack.ids[0]}, signed=False, **turn)[0] == 403
    assert _press(service, {"question": slack.ids[0]}, **{"X-Forwarded-For": "203.0.113.9"})[0] == 404
    assert _decision(out) == "block"


def test_a_press_does_not_count_again_later_or_for_another_question(service, slack):
    slack.press = {}
    assert _decision(_ask(service)) == "allow"
    assert _press(service, {"question": slack.ids[0]})[1]["detail"] == send_questions.GONE
    slack.press = {"question": slack.ids[0]}
    assert _decision(_ask(service)) == "block"
    assert slack.told[-1][1]["detail"] == send_questions.GONE and slack.ids[0] != slack.ids[1]


def test_the_asking_turn_is_not_told_the_question_id(service, slack):
    out = _ask(service)
    out["thread"].join(20)
    assert slack.ids[0] not in json.dumps(out["got"])


# --- the page -----------------------------------------------------------------

class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _open(url, user="harp@example.com", form=None, turn=False):
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    headers = {**({"X-Test-User": user} if user else {}), **({"X-Test-Turn": "1"} if turn else {})}
    try:
        with urllib.request.build_opener(_Stay).open(
                urllib.request.Request(url, data=data, headers=headers), timeout=30) as r:
            return r.status, r.read().decode(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


@pytest.fixture
def page(service, slack, monkeypatch):
    """A question on a Slack app without buttons, and the address of its page."""
    from neo.core import identity
    monkeypatch.setenv("APPROVAL_TIMEOUT_SEC", "5")
    monkeypatch.setattr(email, "_buttons_arrive", lambda token: False)
    monkeypatch.setattr(email, "_page", lambda approver: f"{service}/approve/send")
    monkeypatch.setattr(identity, "resolve_identity",
                        lambda **kw: "harp@example.com" if kw.get("slack_user_id") == ME else None)
    out = _ask(service, {**SEND, "tool_input": {"to": "jordan@example.org", "body": "<b>hi</b> & bye"}})
    _wait(lambda: slack.posted)
    out["url"] = re.search(r"<(http://[^|>]+/approve/send/[^|>]+)\|", slack.posted[0]).group(1)
    yield out
    out["thread"].join(20)


def _nonce(text):
    return re.search(r'name="form" value="([^"]+)"', text).group(1)


def test_the_page_shows_the_question_and_takes_one_answer(page, slack):
    code, text, headers = _open(page["url"])
    assert code == 200 and "&lt;b&gt;hi&lt;/b&gt;" in text and "<b>hi" not in text
    assert "no-store" in headers["Cache-Control"] and slack.ids == []
    css = re.search(r"<style>(.*?)</style>", text, re.S).group(1)
    style = base64.b64encode(hashlib.sha256(css.encode()).digest()).decode()
    assert f"'sha256-{style}'" in headers["Content-Security-Policy"]     # else the browser drops it
    form = {"form": _nonce(text), "answer": "yes"}
    assert "Approved" in _open(page["url"], form=form)[1]
    assert _decision(page) == "allow"
    assert _open(page["url"], form=form)[0] == 410 == _open(page["url"])[0]


def test_the_page_can_say_no(page):
    form = {"form": _nonce(_open(page["url"])[1]), "answer": "no"}
    assert "Not sent" in _open(page["url"], form=form)[1] and _decision(page) == "block"


def test_nobody_else_and_no_turn_can_use_the_page(page):
    form = {"form": _nonce(_open(page["url"])[1]), "answer": "yes"}
    for who in ({"user": "other@example.com"}, {"user": ""}, {"turn": True}):
        for f in (None, form):
            code, text, headers = _open(page["url"], form=f, **who)
            assert code in (302, 403) and "jordan@example.org" not in text and _nonce_free(text)
            assert code == 403 or headers["Location"].startswith("/login?next=%2Fapprove%2Fsend%2F")
    for bad in ({"answer": "yes"}, {"form": "x", "answer": "yes"}, {**form, "answer": "maybe"}, {}):
        assert _open(page["url"], form=bad)[0] in (400, 409)
    assert _decision(page) == "block"          # and opening it decided nothing


def _nonce_free(text):
    return 'name="form"' not in text


def test_where_neither_works_nothing_is_asked_and_nothing_sent(hook, service, slack, monkeypatch):
    monkeypatch.setattr(email, "_buttons_arrive", lambda token: False)
    slack.replies = [{"ts": "2.0", "user": ME, "text": "yes"}]
    r = hook(service, SEND, tp.mint(41, "harp@example.com"))
    assert r.returncode == 2 and "needs a button" in r.stderr and slack.posted == []


# --- a Neo job without a task -------------------------------------------------

def _signed(service, body, good=True):
    data = json.dumps(body).encode()
    mark = internal_auth.sign("/internal/turn/send-approval", data)
    return _post(service, data, **{internal_auth.HEADER: mark if good else mark[:-4] + "0000"})


def test_a_job_with_no_task_asks_with_the_service_signature(service, slack):
    body = {"guard": "pretooluse_email_send.py", "payload": SEND}
    code, out = _signed(service, body, good=False)
    assert (code, out["error"]) == (403, "unsigned_internal_call") and slack.posted == []
    slack.press = {}
    assert _signed(service, body)[1]["decision"] == "allow"
    assert "a Neo job with no task" in slack.posted[0]


def test_a_guard_that_can_read_the_settings_asks_the_service_too(service, slack, tmp_path):
    """The hook of a turn under Neo's own account: no token, only the file."""
    settings = tmp_path / "own.env"
    settings.write_text("VULCAN_SESSION_SECRET=test-secret-not-prod\n")

    def go():
        return subprocess.run(
            [str(HOOKS / "pretooluse_email_send.sh")], input=json.dumps(SEND), text=True,
            capture_output=True, timeout=60, cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NEO_ENV_FILE": str(settings),
                 "NEO_TURN_STORE_URL": f"{service}/internal/turn/store"})
    slack.press = {}
    r = go()
    assert (r.returncode, r.stderr) == (0, "") and len(slack.posted) == 1
    slack.replies = [{"ts": "2.0", "user": ME, "text": "yes"}]
    assert go().returncode == 2 and len(slack.posted) == 2


def test_the_app_has_the_answer_routes():
    src = (Path(R.__file__).parents[1] / "app.py").read_text()
    assert "register_send_answer_router(app)" in src
