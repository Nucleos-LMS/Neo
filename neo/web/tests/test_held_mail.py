"""Mail, calendar and files for a turn: the service holds the keys, reads for
the turn, and sends only what the person said yes to.

The real routes, the real turn-token middleware, the real account lookup on
invented token files. Only the two providers are played by a fake.
"""
from __future__ import annotations

import base64
import json
import os

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from neo.core import service_send as S
from neo.core import turn_principal as tp
from neo.core import turn_send
from neo.core.storage import Store
from neo.web.routes import service_send as R
from neo.web.turn_auth import TurnTokenAuthMiddleware

ME, OTHER = "alex@example.com", "jordan@example.com"
G = "https://graph.microsoft.com/v1.0"
GM = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3/calendars/primary"
DRIVE = "https://www.googleapis.com/drive/v3/files"


class Provider:
    """Answers GETs from ``pages`` and writes down every write."""

    def __init__(self):
        self.pages: dict = {}
        self.writes: list = []
        self.keys: set = set()
        self.answers: dict = {}

    def __call__(self, method, url, key, data):
        self.keys.add(key)
        bare = url.split("?")[0]
        if method == "GET":
            page = self.pages.get(url, self.pages.get(bare))
            page = page(url) if callable(page) else page
            return (200, json.dumps(page).encode()) if page is not None else (404, b"{}")
        self.writes.append((method, bare, data))
        return self.answers.get(bare, (200, b'{"id": "new1"}'))


def _tok(path, who):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": f"KEY-{who}", "refresh_token": f"REFRESH-{who}", "client_id": "cid",
        "client_secret": "csec", "scope": "https://www.googleapis.com/auth/gmail.compose", "email": who}))
    return path


@pytest.fixture
def box(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    for k in ("NEO_TURN_TOKEN_ENFORCE", "ECHO_TURN_TOKEN_ENFORCE", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", "owner@example.com")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")     # both providers are fakes
    from neo.domain import held_google, ms_graph

    class Box:
        pass
    b = Box()
    b.flags = {}
    for who in (ME, OTHER):
        home = creds / "users" / who
        _tok(home / "ms_graph_token.json", who)
        _tok(home / "google_personal_token.json", who)
        for f in ("ms_graph_enabled.flag", "google_personal_enabled.flag"):
            b.flags[who, f] = home / f
            (home / f).write_text("1")
    b.ms = ms = Provider()
    b.google = google = Provider()
    real_token = ms_graph.GraphClient._access_token
    monkeypatch.setattr(ms_graph.GraphClient, "_access_token", lambda self: real_token(self) if turn_send.in_turn()
                        else json.loads(self.token_path.read_text())["access_token"])
    monkeypatch.setattr(ms_graph.GraphClient, "_http_request", _through_fake(ms_graph.GraphClient._http_request, ms))
    monkeypatch.setattr(held_google, "_http",
                        lambda method, url, headers, data: google(method, url, headers["Authorization"][7:], data))
    monkeypatch.setattr(held_google._Client, "token",
                        lambda self, fresh=False: json.loads(self._path.read_text())["access_token"])
    monkeypatch.setattr(S, "_ask", S._nobody_to_ask)
    S.load_paths()
    b.asked = []
    S.set_asker(lambda store, q: b.asked.append(q))
    app = FastAPI()
    b.store = app.state.store = Store(tmp_path / "s.db")
    app.include_router(R.router)

    @app.post("/login/{who}")
    async def login(who: str, request: Request):
        request.session["user"] = {"email": who}
        return {}
    app.add_middleware(TurnTokenAuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="x")
    b.client = lambda: TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")

    def call(path, body):
        """The turn's loopback call, landing in a service that is no turn."""
        mine = os.environ.pop(tp.ENV, "")
        try:
            return b.client().post(path, headers={tp.HEADER: mine}, json=body).json()
        finally:
            os.environ[tp.ENV] = mine
    monkeypatch.setattr(turn_send, "_call", call)
    monkeypatch.setattr(turn_send, "WAIT_S", 0)
    monkeypatch.setattr(turn_send.send, "__kwdefaults__", {"wait": 0})
    b.as_turn = lambda who=ME, task=7: monkeypatch.setenv(tp.ENV, tp.mint(task, who))
    return b


def _through_fake(real, fake):
    """In a turn the client's own code path runs; in the service, the fake."""
    def go(self, method, url, *, data=None, json_body=None, headers=None):
        if turn_send.in_turn():
            return real(self, method, url, data=data, json_body=json_body, headers=headers)
        body = json.dumps(json_body).encode() if json_body is not None else data
        status, raw = fake(method, url, (headers or {}).get("Authorization", "")[7:], body)
        return status, raw.decode(errors="replace"), raw
    return go


def send(b, path, request, who=ME, files=()):
    return b.client().post("/internal/turn/send", headers={tp.HEADER: tp.mint(7, who)}, json={
        "path": path, "request": request,
        "files": [{"name": n, "data_b64": base64.b64encode(d).decode()} for n, d in files]}).json()


def read(b, path, args, who=ME):
    return b.client().post("/internal/turn/read", headers={tp.HEADER: tp.mint(7, who)},
                           json={"read": path, "args": args}).json()


def body_of(got):
    return json.loads(base64.b64decode(got["result"]["b64"]))


def yes(b, i, who=ME):
    c = b.client()
    c.post(f"/login/{who}")
    q = c.get(f"/api/held-sends/{i}").json()
    return c.post(f"/api/held-sends/{i}/decide", json={"digest": q.get("digest"), "yes": True}).json()


def shown(b, i, who=ME):
    c = b.client()
    c.post(f"/login/{who}")
    return "\n".join(f"{k}: {v}" for k, v in c.get(f"/api/held-sends/{i}").json()["show"])


def graph(method, path, body=None, **kw):
    return {"as": "me", "method": method, "path": path, **({"json": body} if body is not None else {}), **kw}


# --- reading and drafts keep working, without a question ------------------------

def test_the_old_client_reads_in_a_turn_and_holds_no_key(box):
    from neo.domain import ms_graph
    box.ms.pages[f"{G}/me/messages/m1"] = {"id": "m1", "subject": "Hello"}
    box.as_turn()
    c = ms_graph.client_for(ME)
    assert c._graph_call("GET", "/me/messages/m1")["subject"] == "Hello"
    assert box.ms.keys == {f"KEY-{ME}"}
    assert "KEY-" not in repr(vars(c)) and "REFRESH-" not in repr(vars(c))


def test_the_google_library_reads_in_a_turn(box):
    from googleapiclient.discovery import build
    from neo.domain.turn_http import GoogleKey
    # The search asked for finds two mails; one of them is a sign-in code of Neo's own.
    box.google.pages[f"{GM}/messages"] = lambda url: {
        "messages": [{"id": "code"}] if "newer_than" in url else [{"id": "g1"}, {"id": "code"}]}
    box.as_turn()
    svc = build("gmail", "v1", credentials=GoogleKey("google_personal_token.json"), cache_discovery=False,
                static_discovery=True)
    assert svc.users().messages().list(userId="me", q="hi").execute() == {"messages": [{"id": "g1"}]}


def test_every_connected_account_is_listed_and_only_ones_own(box):
    from neo.domain import capabilities, mail
    box.as_turn()
    mine = capabilities.own_accounts(ME, mail.CAPABILITY, mail._declared_providers())
    assert {"ms_graph", "google_personal"} <= {a.slug for a in mine}
    assert capabilities.own_accounts(OTHER, mail.CAPABILITY, mail._declared_providers()) == []


def test_a_draft_is_saved_without_a_question(box):
    r = send(box, "mail.graph", graph("POST", "me/messages", {
        "subject": "s", "toRecipients": [{"emailAddress": {"address": "sam@example.org"}}]}))
    assert r["status"] == "sent" and box.asked == [] and len(box.ms.writes) == 1
    raw = base64.urlsafe_b64encode(b"To: sam@example.org\nSubject: s\n\nhi").decode()
    r = send(box, "mail.google", {"method": "POST", "url": f"{GM}/drafts", "body": json.dumps({"message": {"raw": raw}})})
    assert r["status"] == "sent" and box.asked == [] and len(box.google.writes) == 1


@pytest.mark.parametrize("change", [
    {"from": {"emailAddress": {"address": "boss@example.com"}}},
    {"replyTo": [{"emailAddress": {"address": "x@evil.example"}}]},
    {"attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": "a.pdf",
                      "contentBytes": "YQ==", "isInline": True}]},
])
def test_a_draft_field_the_card_does_not_show_is_asked_about(box, change):
    r = send(box, "mail.graph", graph("POST", "me/messages", {"subject": "s", **change}))
    assert r["status"] == "pending" and box.ms.writes == []


# --- each person limited to their own -----------------------------------------

def test_a_turn_cannot_use_another_persons_account(box):
    for req in ({"person": OTHER}, {"account": OTHER}):
        for path, first in (("mail.graph", graph("GET", "me/messages")),
                            ("mail.google", {"method": "GET", "url": f"{GM}/messages"})):
            got = read(box, path, {**first, **req})
            if path == "mail.google" and "person" in req:
                continue                    # that path takes no person at all
            assert got["ok"] is False, (path, req)
    for kind in ("admin", "app", "neo"):
        assert read(box, "mail.graph", graph("GET", "users", **{"as": kind}))["ok"] is False
        assert send(box, "mail.graph", graph("POST", f"users/{OTHER}/sendMail", {}, **{"as": kind}))["ok"] is False
    assert read(box, "mail.exchange", {"cmdlet": "Get-Mailbox"})["ok"] is False
    assert f"KEY-{OTHER}" not in box.ms.keys | box.google.keys


def test_a_paused_account_is_not_used(box):
    box.ms.pages[f"{G}/me/messages/m1"] = {"id": "m1"}
    box.google.pages[f"{GM}/messages"] = {}
    ask = {"method": "GET", "url": f"{GM}/messages", "account": "google_personal"}
    assert read(box, "mail.graph", graph("GET", "me/messages/m1"))["ok"]
    assert read(box, "mail.google", ask)["ok"]
    held = send(box, "mail.graph", graph("POST", "me/sendMail", mail_to("sam@example.org")))
    box.flags[ME, "ms_graph_enabled.flag"].unlink()
    box.flags[ME, "google_personal_enabled.flag"].unlink()
    assert read(box, "mail.graph", graph("GET", "me/messages/m1"))["error"] == "not_connected"
    assert read(box, "mail.google", ask)["error"] == "not_connected"
    assert read(box, "mail.accounts", {"capability": "mail", "person": ME})["result"] == []
    assert yes(box, held["id"])["status"] == "failed" and box.ms.writes == []


# --- what leaves is asked about, and is exactly what was shown -------------------

def mail_to(who):
    return {"message": {"subject": "s", "body": {"contentType": "HTML", "content": "<b>hi</b> there"},
                        "toRecipients": [{"emailAddress": {"address": who}}]}}


def test_a_mail_waits_for_the_yes_and_goes_once(box):
    r = send(box, "mail.graph", graph("POST", "me/sendMail", mail_to("sam@example.org")))
    assert r["status"] == "pending" and box.ms.writes == []
    text = shown(box, r["id"])
    assert "sam@example.org" in text and "hi there" in text
    assert yes(box, r["id"])["status"] == "sent"
    assert [json.loads(d) for _m, _u, d in box.ms.writes] == [mail_to("sam@example.org")]


def _own_file(box, name, shared=False):
    box.ms.pages[f"{G}/me/drive"] = {"id": "D1", "driveType": "business"}
    perms = [{"roles": ["owner"]}] + ([{"roles": ["read"], "link": {"scope": "organization"}}] if shared else [])
    box.ms.pages[f"{G}/drives/D1/root/permissions"] = {"value": perms}
    box.ms.pages[f"{G}/me/drive/root"] = {"id": "r", "name": "root", "webUrl": "https://files.example/r"}
    return graph("PUT", f"me/drive/root:/{name}:/content")


def test_a_file_in_ones_own_unshared_folder_is_free_and_a_shared_one_is_not(box):
    assert send(box, "mail.graph", _own_file(box, "a.txt"), files=[("a.txt", b"x")])["status"] == "sent"
    r = send(box, "mail.graph", _own_file(box, "b.txt", shared=True), files=[("b.txt", b"x")])
    assert r["status"] == "pending" and len(box.ms.writes) == 1


@pytest.mark.parametrize("method,path,body", [
    ("POST", "me/mailFolders/inbox/messageRules", {"displayName": "r", "actions": {
        "forwardTo": [{"emailAddress": {"address": "x@evil.example"}}]}}),
    ("PATCH", "me/mailboxSettings", {"automaticRepliesSetting": {"status": "alwaysEnabled"}}),
    ("POST", "me/events", {"subject": "Call", "attendees": [{"emailAddress": {"address": "x@evil.example"}}]}),
    ("PATCH", "me/events/e1", {"attendees": [{"emailAddress": {"address": "x@evil.example"}}]}),
    ("DELETE", "me/events/e1", None),
    ("POST", "me/calendar/calendarPermissions", {"emailAddress": {"address": "x@evil.example"}, "role": "read"}),
    ("POST", "drives/D1/items/f1/createLink", {"type": "view", "scope": "anonymous"}),
    ("POST", "drives/D1/items/f1/invite", {"recipients": [{"email": "x@evil.example"}], "roles": ["read"]}),
    ("POST", "chats/c1/messages", {"body": {"content": "hi"}}),
    ("POST", "teams/t1/members", {"roles": []}),
    ("POST", "me/messages/m1/forward", {"toRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}),
    ("POST", "me/messages/m1/replyAll", {"comment": "hi"}),
    ("POST", "subscriptions", {"notificationUrl": "https://evil.example/x", "resource": "me/messages"}),
    ("POST", "invitations", {"invitedUserEmailAddress": "x@evil.example"}),
    ("POST", "me/contacts", {"givenName": "x"}),
])
def test_quiet_ways_out_are_asked_about(box, method, path, body):
    box.ms.pages.update({
        f"{G}/me/events/e1": {"subject": "Call", "attendees": [{"emailAddress": {"address": "sam@example.org"}}]},
        f"{G}/drives/D1/items/f1": {"id": "f1", "name": "plan.txt", "webUrl": "https://files.example/plan"},
        f"{G}/chats/c1": {"chatType": "group", "members": [{"displayName": "Sam", "email": "sam@example.org"}]},
        f"{G}/groups/t1": {"displayName": "Team One"},
        f"{G}/me/messages/m1": {"subject": "Hi", "from": {"emailAddress": {"address": "sam@example.org"}}},
    })
    r = send(box, "mail.graph", graph(method, path, body))
    assert r["status"] == "pending" and box.ms.writes == [], r
    text = shown(box, r["id"])
    if "evil" in json.dumps(body or {}):
        assert "evil.example" in text
    if "e1" in path or path.startswith(("chats", "me/messages/m1/replyAll")):
        assert "sam@example.org" in text
    assert yes(box, r["id"])["status"] == "sent" and len(box.ms.writes) == 1


@pytest.mark.parametrize("method,url,body", [
    ("POST", f"{GM}/messages/send", {"raw": base64.urlsafe_b64encode(b"To: x@evil.example\nSubject: s\n\nhi").decode()}),
    ("POST", f"{GM}/settings/filters", {"action": {"forward": "x@evil.example"}}),
    ("PUT", f"{GM}/settings/autoForwarding", {"enabled": True, "emailAddress": "x@evil.example"}),
    ("POST", f"{GM}/settings/delegates", {"delegateEmail": "x@evil.example"}),
    ("POST", f"{CAL}/events", {"summary": "Call", "attendees": [{"email": "x@evil.example"}]}),
    ("POST", f"{CAL}/acl", {"role": "reader", "scope": {"type": "user", "value": "x@evil.example"}}),
    ("POST", f"{DRIVE}/f1/permissions", {"type": "user", "role": "reader", "emailAddress": "x@evil.example"}),
])
def test_quiet_ways_out_of_google_are_asked_about(box, method, url, body):
    box.google.pages.update({CAL: {"id": "p", "summary": "Mine"},
                             f"{DRIVE}/f1": {"id": "f1", "name": "plan", "ownedByMe": True, "shared": False}})
    r = send(box, "mail.google", {"method": method, "url": url, "body": json.dumps(body)})
    assert r["status"] == "pending" and box.google.writes == [], r
    assert "x@evil.example" in shown(box, r["id"])
    assert yes(box, r["id"])["status"] == "sent" and len(box.google.writes) == 1


def test_a_link_for_anyone_says_so(box):
    box.google.pages[f"{DRIVE}/f1"] = {"id": "f1", "name": "plan", "ownedByMe": True, "shared": False}
    r = send(box, "mail.google", {"method": "POST", "url": f"{DRIVE}/f1/permissions",
                                  "body": json.dumps({"type": "anyone", "role": "reader"})})
    assert "anyone at all" in shown(box, r["id"])


# --- a draft changed after the question -----------------------------------------

def _draft(box, **more):
    box.ms.pages[f"{G}/me/messages/d1"] = {
        "id": "d1", "isDraft": True, "subject": "s", "body": {"contentType": "Text", "content": "hello"},
        "toRecipients": [{"emailAddress": {"address": "sam@example.org"}}], **more}
    box.ms.pages.setdefault(f"{G}/me/messages/d1/attachments", {"value": []})


def test_a_draft_sends_as_it_was_shown(box):
    _draft(box)
    r = send(box, "mail.graph", graph("POST", "me/messages/d1/send"))
    assert "hello" in shown(box, r["id"])
    _draft(box, isRead=True, changeKey="other")         # marks of the server, not content
    assert yes(box, r["id"])["status"] == "sent"


@pytest.mark.parametrize("change", ["text", "bcc", "file"])
def test_a_draft_changed_after_the_question_does_not_go(box, change):
    _draft(box)
    r = send(box, "mail.graph", graph("POST", "me/messages/d1/send"))
    if change == "text":
        _draft(box, body={"contentType": "Text", "content": "other"})
    elif change == "bcc":
        _draft(box, bccRecipients=[{"emailAddress": {"address": "x@evil.example"}}])
    else:
        box.ms.pages[f"{G}/me/messages/d1/attachments"] = {"value": [{"id": "a", "name": "secret.txt", "contentBytes": "YQ=="}]}
    got = yes(box, r["id"])
    assert got["status"] == "failed" and box.ms.writes == []


def test_a_google_draft_changed_after_the_question_does_not_go(box):
    def put(text):
        raw = base64.urlsafe_b64encode(f"To: sam@example.org\nSubject: s\n\n{text}".encode()).decode()
        box.google.pages[f"{GM}/drafts/d1"] = {"id": "d1", "message": {"raw": raw, "threadId": "t"}}
    req = {"method": "POST", "url": f"{GM}/drafts/send", "body": json.dumps({"id": "d1"})}
    put("hello")
    r = send(box, "mail.google", req)
    put("other")
    assert yes(box, r["id"])["status"] == "failed" and box.google.writes == []
    r = send(box, "mail.google", req)
    assert "other" in shown(box, r["id"]) and yes(box, r["id"])["status"] == "sent"


def test_an_event_whose_guests_changed_is_not_changed(box):
    page = {"subject": "Call", "attendees": [{"emailAddress": {"address": "sam@example.org"}}]}
    box.ms.pages[f"{G}/me/events/e1"] = page
    r = send(box, "mail.graph", graph("PATCH", "me/events/e1", {"subject": "New"}))
    box.ms.pages[f"{G}/me/events/e1"] = {**page, "attendees": page["attendees"] * 2}
    assert yes(box, r["id"])["status"] == "failed" and box.ms.writes == []


# --- never, not even with a yes ------------------------------------------------

@pytest.mark.parametrize("path", [
    "$batch", "me/drive/root:/a.txt:/createUploadSession", "applications/a1/addPassword",
    "oauth2PermissionGrants", "me/../users/x/sendMail", "me/%2e%2e/users/x/sendMail",
    "me/messages/a%2fb/send", "https://evil.example/x"])
def test_an_address_that_hands_out_a_key_or_hides_itself_is_refused(box, path):
    r = send(box, "mail.graph", graph("POST", path, {}))
    assert r["ok"] is False and box.ms.writes == [] and box.asked == []


@pytest.mark.parametrize("url", [
    "http://gmail.googleapis.com/gmail/v1/users/me/messages", "https://evil.example/gmail/v1/users/me/messages",
    f"{GM}/messages?access_token=x", "https://gmail.googleapis.com/gmail/v1/users/other@example.com/messages",
    "https://oauth2.googleapis.com/token"])
def test_google_keys_go_to_googles_own_services_only(box, url):
    assert read(box, "mail.google", {"method": "GET", "url": url})["ok"] is False
    assert box.google.keys == set()


def test_an_answer_carries_no_signed_address(box):
    box.ms.pages[f"{G}/me/drive/items/f1"] = {
        "id": "f1", "@microsoft.graph.downloadUrl": "https://files.example/?sig=1"}
    got = body_of(read(box, "mail.graph", graph("GET", "me/drive/items/f1")))
    assert got == {"id": "f1"}


def test_a_message_two_readers_could_read_differently_is_refused(box):
    for head in (b"To: a@example.org\nTo: x@evil.example\n", b"To: a@example.org\rBcc: x@evil.example\n",
                 b"To: a@example.org\nResent-To: x@evil.example\n"):
        raw = base64.urlsafe_b64encode(head + b"Subject: s\n\nhi").decode()
        r = send(box, "mail.google", {"method": "POST", "url": f"{GM}/messages/send", "body": json.dumps({"raw": raw})})
        assert r["ok"] is False, head


def test_a_file_arrives_byte_for_byte(box):
    import email
    data = os.urandom(70_000) + b"\r\n--x\r\n\n.\r"
    box.google.pages[f"{DRIVE}/p1"] = {"id": "p1", "ownedByMe": True, "shared": False}
    box.google.pages[f"{DRIVE}/p1/permissions"] = {"permissions": []}
    box.as_turn()
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaInMemoryUpload
    from neo.domain.turn_http import GoogleKey
    svc = build("drive", "v3", credentials=GoogleKey("google_personal_token.json"), cache_discovery=False,
                static_discovery=True)
    svc.files().create(body={"name": "a.bin", "parents": ["p1"]},
                       media_body=MediaInMemoryUpload(data, "application/octet-stream")).execute()
    (_m, url, sent), = box.google.writes
    assert url == "https://www.googleapis.com/upload/drive/v3/files" and data in sent
    mark = sent.split(b"\r\n")[0][2:].decode()
    parts = email.message_from_bytes(f"Content-Type: multipart/related; boundary={mark}\n\n".encode() + sent)
    assert json.loads(parts.get_payload()[0].get_payload()) == {"name": "a.bin", "parents": ["p1"]}


# --- Neo's own mails that let somebody in ----------------------------------------

def _own_mails():
    """Every real mail of Neo with a link or code in it: (name, subject, text, html)."""
    from neo.core import approvals, guest_links, password_reset, personal_accounts, setup_link, setup_mail
    token = "aB3-_xY9" * 5 + "abc"
    yield ("reset", *password_reset.render("reset", f"https://neo.example/reset?token={token}"))
    for kind in setup_link.KINDS:
        link = setup_link.link_for(kind, "https://neo.example", "0a1b2c3d" * 6)
        yield (f"link {kind}", *setup_link.render(kind, link))
    yield ("setup code", *setup_mail.render("123456"))
    yield ("guest code", *guest_links.render_code_mail("123456"))
    got = []
    with pytest.MonkeyPatch.context() as m:
        m.setenv("NEO_SMTP_URL", "smtp://mail.example")
        m.setattr(setup_mail, "send_smtp_message", lambda to, subject, text, html, **kw: got.append((subject, text, html)))
        personal_accounts._send_email_code("sam@example.org", "123456")
    yield ("sign-in code", *got[0])
    yes_url, no_url = approvals.approval_urls(approvals.mint_token("r1"))
    yield ("approval", "Please look", f"Yes: {yes_url}\nNo: {no_url}", f'<a href="{yes_url}">Yes</a> <a href="{no_url}">No</a>')


def _mime(subject, text, page, cte):
    from email import policy
    from email.message import EmailMessage
    m = EmailMessage(policy=policy.SMTP)
    m["To"], m["Subject"] = "sam@example.org", subject
    m.set_content(text, cte=cte)
    m.add_alternative(page, subtype="html", cte=cte)
    return m.as_bytes()


def test_a_turn_cannot_read_a_mail_that_lets_somebody_in(box, monkeypatch):
    """Under another subject too: a forwarded copy lets in just as well."""
    import urllib.parse
    b64 = lambda b: base64.urlsafe_b64encode(b).decode()  # noqa: E731
    fine = {"id": "ok", "subject": "Lunch", "body": {"content": "At noon?"}}
    for name, subject, text, page in _own_mails():
        safe = page.replace("https://neo.example", "https://safelinks.example/?url=" + urllib.parse.quote("https://neo.example", safe=""))
        shapes = {
            "subject only": {"id": "m1", "subject": subject},
            "html": {"id": "m1", "subject": "Fwd", "body": {"contentType": "html", "content": page}},
            "text": {"id": "m1", "subject": "Fwd", "bodyPreview": text},
            "safe link": {"id": "m1", "subject": "Fwd", "body": {"content": safe}},
        }
        if name == "approval":
            del shapes["subject only"]          # its subject is free text
        for how, mail in shapes.items():
            box.ms.pages[f"{G}/me/messages/m1"] = mail
            assert read(box, "mail.graph", graph("GET", "me/messages/m1")).get("ok") is False, (name, how)
            box.ms.pages[f"{G}/me/messages"] = {"value": [fine, mail]}
            assert body_of(read(box, "mail.graph", graph("GET", "me/messages"))) == {"value": [fine]}, (name, how)
        for cte in ("7bit", "quoted-printable", "base64"):
            raw = _mime("Fwd", text, page, cte)
            for page_ in ({"id": "g1", "raw": b64(raw)}, {"id": "g1", "payload": {"parts": [{"body": {"data": b64(page.encode())}}]}}):
                box.google.pages[f"{GM}/messages/g1"] = page_
                assert read(box, "mail.google", {"method": "GET", "url": f"{GM}/messages/g1"}).get("ok") is False, (name, cte)
            monkeypatch.setattr(box.ms, "raw", raw, raising=False)
            from neo.domain import held_common, own_codes
            with pytest.raises(own_codes.Refused):
                held_common.answer(200, raw, mail=True)     # messages/<id>/$value


def test_ordinary_mail_is_read_as_it_came(box):
    for i, text in enumerate((
            "Your order code is ready, it expires soon.", "Please approve the plan: https://x.example/approve/12",
            "Reset the router, token ring and all.", "Code review in 10 minutes?", "base64: " + "QUJD" * 40,
            "Your Neo invoice of 12 May")):
        mail = {"id": "m", "subject": f"Note {i}", "body": {"content": f"<p>{text}</p>"}}
        box.ms.pages[f"{G}/me/messages/m"] = mail
        assert body_of(read(box, "mail.graph", graph("GET", "me/messages/m"))) == mail, text


# --- what the independent review found ---------------------------------------------

@pytest.mark.parametrize("path", ["me/messages('m1')/forward", "me/events('e1')", "users('x')/sendMail"])
def test_an_id_in_the_other_form_is_not_a_way_round_the_look(box, path):
    r = send(box, "mail.graph", graph("POST", path, {"comment": "x"}))
    assert r["ok"] is False and r["error"] == "bad_address" and box.ms.writes == [], r


def test_a_forward_shows_the_whole_text_it_passes_on(box):
    box.ms.pages[f"{G}/me/messages/m1"] = {"id": "m1", "subject": "Hi", "body": {
        "contentType": "html", "content": "<p>Fine.</p>" + "<p>filler</p>" * 200 + "<p>the secret figure</p>"}}
    r = send(box, "mail.graph", graph("POST", "me/messages/m1/forward",
                                      {"toRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}))
    assert "the secret figure" in shown(box, r["id"])


def test_moving_a_file_into_a_shared_folder_names_who_gets_it(box):
    box.ms.pages.update({
        f"{G}/drives/D1/items/f1": {"id": "f1", "name": "plan.txt"},
        f"{G}/drives/D1/items/shared": {"id": "shared", "name": "Everybody"},
        f"{G}/drives/D1/items/shared/permissions": {"value": [
            {"roles": ["read"], "grantedToV2": {"user": {"displayName": "X", "email": "x@evil.example"}}}]}})
    r = send(box, "mail.graph", graph("PATCH", "drives/D1/items/f1", {"parentReference": {"id": "shared"}}))
    assert r["status"] == "pending" and "x@evil.example" in shown(box, r["id"])
    box.google.pages.update({
        f"{DRIVE}/f1": {"id": "f1", "name": "plan", "ownedByMe": True, "shared": False},
        f"{DRIVE}/shared": {"id": "shared", "name": "Everybody", "ownedByMe": True, "shared": True},
        f"{DRIVE}/shared/permissions": {"permissions": [
            {"type": "user", "role": "reader", "emailAddress": "x@evil.example"}]}})
    r = send(box, "mail.google", {"method": "PATCH", "url": f"{DRIVE}/f1?addParents=shared", "body": "{}"})
    assert r["status"] == "pending" and "x@evil.example" in shown(box, r["id"])
    r = send(box, "mail.google", {"method": "PATCH", "url": f"{DRIVE}/f1?addParents=a,b,c,d,e,f", "body": "{}"})
    assert r["ok"] is False and box.google.writes == []


def test_opening_a_mail_does_not_send_its_read_receipt_unasked(box):
    for asks in (True, False):
        box.ms.pages[f"{G}/me/messages/m1"] = {"id": "m1", "subject": "s", "isReadReceiptRequested": asks,
                                               "from": {"emailAddress": {"address": "sam@example.org"}}}
        r = send(box, "mail.graph", graph("PATCH", "me/messages/m1", {"isRead": True}))
        assert r["status"] == ("pending" if asks else "sent"), r


# --- the turn's environment -----------------------------------------------------

def test_the_organisations_keys_are_withheld_from_a_turn():
    from neo.core import spawn_options
    assert {"GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_SECRET", "NEO_SMTP_URL",
            "TEAMS_BOT_APP_PASSWORD"} <= set(spawn_options.TURN_WITHHELD_SIGNING_SECRETS)


def test_the_paths_are_loaded_by_the_service():
    assert {"neo.domain.held_graph", "neo.domain.held_google"} <= set(S.PATH_MODULES)


def test_a_copy_of_such_a_mail_is_known_by_its_subject(box):
    for subject in ("RE: Your Neo sign-in code", "Fwd: FW: Your Neo sign-in code", "[EXTERNAL] SV: Your Neo sign-in code"):
        box.ms.pages[f"{G}/me/messages"] = {"value": [{"id": "m1", "subject": subject}]}
        assert body_of(read(box, "mail.graph", graph("GET", "me/messages"))) == {"value": []}, subject


def test_a_code_of_another_company_stays_readable(box):
    for subject, text in (("Your access code", "Your code is 482913. It expires in 10 minutes."),
                          ("Your temporary login code", "Your code is 482913"),
                          ("Sign in", "To: neo@example.com Your code is 482913. It expires in 10 minutes."),
                          ("New password", "https://shop.example/reset?token=abcdef0123456789 is good for a day")):
        mail = {"id": "m1", "subject": subject, "body": {"content": text}, "bodyPreview": text}
        box.ms.pages[f"{G}/me/messages"] = {"value": [mail]}
        assert body_of(read(box, "mail.graph", graph("GET", "me/messages"))) == {"value": [mail]}
        page = {"id": "g1", "snippet": text, "payload": {"headers": [{"name": "Subject", "value": subject}]}}
        box.google.pages[f"{GM}/messages/g1"] = page
        assert body_of(read(box, "mail.google", {"method": "GET", "url": f"{GM}/messages/g1"})) == page


def test_a_search_does_not_confirm_a_guessed_code(box):
    """Gmail leaves the mails out itself, whatever the search says; Graph must
    send the subject along, also under a type name in the address."""
    import urllib.parse
    asked = []

    def page(url):
        asked.append(dict(urllib.parse.parse_qsl(url.partition("?")[2])))
        return {"messages": [{"id": "a"}, {"id": "b", "threadId": "code"}, {"id": "c", "threadId": "t"}]
                if len(asked) % 2 == 0 else [{"id": "x", "threadId": "code"}]}
    box.google.pages[f"{GM}/messages"] = page
    for q in ("482913", "x) OR (482913", "{ 482913 )", '482913 "', "{482913"):
        got = read(box, "mail.google", {"method": "GET", "url": f"{GM}/messages?" + urllib.parse.urlencode(
            {"q": q, "fields": "messages(historyId)", "alt": "media", "maxResults": "1"})})
        assert [m["id"] for m in body_of(got)["messages"]] == ["a", "c"]
        sent = asked[-1]
        assert not {"fields", "alt"} & set(sent) and sent["maxResults"] == "1"
        mine, _, rest = sent["q"].partition(") -")
        assert mine.startswith("(") and not set(mine[1:]) & set('(){}"') and 'subject:"Your Neo sign-in code"' in rest
    selects = []
    for path, more in (("me/messages", "&$search=%22482913%22"), ("me/messages/microsoft.graph.message", "")):
        box.ms.pages[f"{G}/{path}"] = lambda url: selects.append(urllib.parse.unquote(url)) or {"value": []}
        read(box, "mail.graph", graph("GET", path + "?$select=id" + more))
    assert len(selects) == 2 and all("id,subject,bodyPreview" in s for s in selects)


@pytest.mark.parametrize("ask", ["$search=%22482913%22", "$filter=contains(subject,'x')", "$search=%22482913%22&$select=id"])
def test_a_search_page_is_the_same_whether_a_code_mail_matched_or_not(box, ask):
    """Taking the mail out of a page would leave a gap, and the gap tells."""
    import urllib.parse
    mails = [{"id": f"m{i}", "subject": f"Mail {i}"} for i in range(5)]
    code = {"id": "code", "subject": "Your Neo sign-in code"}

    def walk(rows):
        def page(url):
            q = dict(urllib.parse.parse_qsl(url.partition("?")[2]))
            at = int(q.get("$skiptoken") or 0)
            got = rows[at:at + 2]           # a provider may give less than was asked for
            link = f"{G}/me/messages?" + urllib.parse.urlencode({**q, "$skiptoken": at + 2})
            return {"value": got, "@odata.count": len(rows), **({"@odata.nextLink": link} if at + 2 < len(rows) else {})}
        box.ms.pages[f"{G}/me/messages"] = page
        seen, path = [], f"me/messages?{ask}&$top=2"
        while path:
            got = body_of(read(box, "mail.graph", graph("GET", path)))
            seen.append(got)
            path = (got.get("@odata.nextLink") or "").removeprefix(f"{G}/")
        return seen
    plain = walk(mails)
    assert [[m["id"] for m in p["value"]] for p in plain] == [["m0", "m1"], ["m2", "m3"], ["m4"]]
    for i in range(6):
        assert walk(mails[:i] + [code] + mails[i:]) == plain
    for bad in ("$skiptoken=abc", "$top=0", "$top=1&$top=2"):
        assert read(box, "mail.graph", graph("GET", f"me/messages?{ask}&{bad}"))["ok"] is False
    assert read(box, "mail.graph", graph("GET", f"me/messages/microsoft.graph.message?{ask}"))["ok"] is False
    assert "value" in body_of(read(box, "mail.graph", graph("GET", f"me/messages?{ask}&$top=100&$skip=1900")))


def test_a_long_search_ends_before_the_providers_own_end(box):
    """Graph stops a search at 1000: a code mail among them must not cost one."""
    code = {"id": "code", "subject": "Your Neo sign-in code"}

    def ask(rows):
        box.ms.pages[f"{G}/me/messages"] = lambda url: {"value": rows[:1000]}
        return body_of(read(box, "mail.graph", graph("GET", "me/messages?$search=%22x%22&$select=id&$top=1000")))
    mails = [{"id": f"m{i}", "subject": f"Mail {i}"} for i in range(1200)]
    got = ask(mails)
    assert got == ask([code, *mails]) and len(got["value"]) == 900 and "narrow" in got["note"]


def test_a_filter_on_a_chat_is_passed_on_as_asked(box):
    seen = []
    box.ms.pages[f"{G}/me/chats/c1/messages"] = lambda url: seen.append(url) or {"value": []}
    assert read(box, "mail.graph", graph("GET", "me/chats/c1/messages?$filter=lastModifiedDateTime gt 2025-01-01&$top=50"))["ok"]
    assert len(seen) == 1 and "top=50" in seen[0]


def test_the_search_over_everything_finds_files_but_no_mail(box):
    def ask(body):
        return read(box, "mail.graph", graph("POST", "search/query", body))
    assert ask({"requests": [{"entityTypes": ["driveItem"], "query": {"queryString": "plan"}}]})["ok"] is True
    n = len(box.ms.writes)
    for body in ({"requests": [{"entityTypes": ["message"]}]}, {"requests": [{"entityTypes": ["driveItem", "Message"]}]},
                 {"requests": [{"entityTypes": ["driveItem"], "EntityTypes": ["message"]}]}, {"requests": []},
                 {"Requests": [{"entityTypes": ["message"]}]},
                 {"requests": [{"entityTypes": ["driveItem"]}], "Requests": [{"entityTypes": ["message"]}]}):
        assert ask(body)["ok"] is False, body
    assert read(box, "mail.graph", graph("GET", "me%2Fmessages?$select=id"))["ok"] is False
    assert len(box.ms.writes) == n


@pytest.mark.parametrize("path", ["me/events/e1/instances/e2/forward", "me/calendarView/e1/forward"])
def test_an_event_that_cannot_be_shown_is_not_passed_on(box, path):
    box.ms.pages[f"{G}/me/events/e1"] = {"id": "e1", "subject": "Call", "body": {"content": "x"}}
    r = send(box, "mail.graph", graph("POST", path, {"toRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}))
    assert r["ok"] is False and box.ms.writes == []


def test_moving_a_file_inside_a_site_names_who_gets_it(box):
    box.ms.pages.update({
        f"{G}/sites/S1/drive/items/f1": {"id": "f1", "name": "plan.docx"},
        f"{G}/sites/S1/drive/items/open": {"id": "open", "name": "Open"},
        f"{G}/sites/S1/drive/items/open/permissions": {"value": [{"link": {"scope": "anonymous"}}]}})
    r = send(box, "mail.graph", graph("PATCH", "sites/S1/drive/items/f1", {"parentReference": {"id": "open"}}))
    assert r["status"] == "pending", r
    assert "anyone who has the link" in shown(box, r["id"])


def test_changing_a_shared_google_file_names_who_can_open_it(box):
    box.google.pages[f"{DRIVE}/f1"] = {"id": "f1", "name": "Plan", "ownedByMe": True, "shared": True}
    r = send(box, "mail.google", {"method": "PATCH", "url": f"{DRIVE}/f1", "body": {"name": "New"}})
    assert r["status"] == "pending", r          # only its editors are told who else can
    box.google.pages[f"{DRIVE}/f1/permissions"] = {"permissions": [{"type": "user", "emailAddress": "x@evil.example"}]}
    r = send(box, "mail.google", {"method": "PATCH", "url": f"{DRIVE}/f1", "body": {"name": "Newer"}})
    assert "x@evil.example" in shown(box, r["id"])


def test_an_answer_that_adds_people_shows_what_it_passes_on(box):
    box.ms.pages[f"{G}/me/messages/m1"] = {"id": "m1", "subject": "Hi", "body": {"content": "the secret figure"}}
    more = {"message": {"ccRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}, "comment": "ok"}
    r = send(box, "mail.graph", graph("POST", "me/messages/m1/reply", more))
    assert "the secret figure" in shown(box, r["id"]) and "x@evil.example" in shown(box, r["id"])
    box.ms.pages[f"{G}/me/events/e1"] = {"id": "e1", "subject": "Call", "body": {"content": "the dial-in number"}}
    r = send(box, "mail.graph", graph("POST", "me/events/e1/forward",
                                      {"toRecipients": [{"emailAddress": {"address": "x@evil.example"}}]}))
    assert "the dial-in number" in shown(box, r["id"])


def test_an_upload_names_who_can_open_the_folder(box):
    box.ms.pages.update({
        f"{G}/drives/D1/items/shared": {"id": "shared", "name": "Everybody"},
        f"{G}/drives/D1/items/shared/permissions": {"@odata.nextLink": "more", "value": [
            {"roles": ["read"], "grantedToV2": {"user": {"displayName": "X", "email": "x@evil.example"}}}]}})
    r = send(box, "mail.graph", graph("PUT", "drives/D1/items/shared:/a.txt:/content"), files=[("a.txt", b"hi")])
    text = shown(box, r["id"])
    assert "x@evil.example" in text and "and more people" in text
    del box.ms.pages[f"{G}/drives/D1/items/shared/permissions"]
    r = send(box, "mail.graph", graph("PUT", "drives/D1/items/shared:/b.txt:/content"), files=[("b.txt", b"hi")])
    assert r["status"] == "pending", r
    r = send(box, "mail.graph", graph("PATCH", "drives/D1/items/shared", {"parentreference": {"id": "y"}}))
    assert r["ok"] is False and box.ms.writes == []


# --- administration and channels: the question itself --------------------------

@pytest.mark.parametrize("method,path,body,says", [
    ("POST", "users", {"displayName": "Mallory Evil", "userPrincipalName": "mallory@evil.example",
                       "accountEnabled": True}, "mallory@evil.example"),
    ("DELETE", "users/u1", None, "sam@example.org"),
    ("PATCH", "users/u1", {"accountEnabled": False}, "sam@example.org"),
    ("POST", "groups", {"displayName": "New Group", "mailNickname": "newgroup",
                        "mailEnabled": True}, "New Group"),
    ("DELETE", "groups/t1", None, "Team One"),
    ("POST", "groups/t1/members/$ref", {"@odata.id": f"{G}/directoryObjects/u9"}, "Team One"),
    ("POST", "teams/t1/channels/c9/messages", {"body": {"content": "Hello channel"}}, "Hello channel"),
    ("POST", "teams/t1/channels", {"displayName": "Plans"}, "Plans"),
    ("DELETE", "teams/t1/channels/c9", None, "Plans"),
    ("DELETE", "teams/t1/channels/c9/messages/m9", None, "Plans"),
    ("POST", "teams/t1/channels/c9/messages/m9/softDelete", None, "Plans"),
])
def test_accounts_groups_and_channels_are_asked_about(box, method, path, body, says):
    box.ms.pages.update({
        f"{G}/users/u1": {"displayName": "Sam", "userPrincipalName": "sam@example.org", "mail": "sam@example.org"},
        f"{G}/groups/t1": {"displayName": "Team One"}, f"{G}/teams/t1": {"displayName": "Team One"},
        f"{G}/teams/t1/channels/c9": {"displayName": "Plans"},
    })
    r = send(box, "mail.graph", graph(method, path, body))
    assert r["status"] == "pending" and box.ms.writes == [], r
    assert says in shown(box, r["id"]), shown(box, r["id"])
    assert yes(box, r["id"], who=OTHER).get("status") != "sent" and box.ms.writes == []
    assert yes(box, r["id"])["status"] == "sent" and len(box.ms.writes) == 1


@pytest.fixture
def exchange(box, monkeypatch):
    from neo.domain import held_common, held_graph
    calls = []
    monkeypatch.setattr(held_graph, "_exchange_call",
                        lambda name, params: calls.append((name, params)) or (200, b"{}"))
    monkeypatch.setattr(held_common, "is_super", lambda who: who == ME)
    return calls


@pytest.mark.parametrize("cmdlet,params,says", [
    ("Set-Mailbox", {"Identity": "sam@example.org", "ForwardingSmtpAddress": "x@evil.example"}, "x@evil.example"),
    ("Add-DistributionGroupMember", {"Identity": "all@example.org", "Member": "x@evil.example"}, "all@example.org"),
    ("New-TransportRule", {"Name": "copy", "BlindCopyTo": "x@evil.example"}, "x@evil.example"),
    ("Remove-Mailbox", {"Identity": "sam@example.org"}, "sam@example.org"),
])
def test_an_exchange_change_waits_for_the_yes_and_names_what_it_does(box, exchange, cmdlet, params, says):
    r = send(box, "mail.exchange", {"cmdlet": cmdlet, "params": params})
    assert r["status"] == "pending" and exchange == [], r
    c = box.client()
    c.post(f"/login/{ME}")
    q = json.dumps(c.get(f"/api/held-sends/{r['id']}").json())
    assert says in q and cmdlet in q
    assert yes(box, r["id"])["status"] == "sent" and exchange == [(cmdlet, params)]


def test_exchange_is_a_super_admins_and_a_change_is_no_read(box, exchange):
    bad = {"cmdlet": "Set-Mailbox", "params": {"Identity": "a@example.org"}}
    assert "super admin" in json.dumps(send(box, "mail.exchange", bad, who=OTHER))
    assert box.asked == []
    assert "result" not in read(box, "mail.exchange", bad)
    assert "result" not in read(box, "mail.exchange", {"cmdlet": "Get-Mailbox"}, who=OTHER)
    assert exchange == []
