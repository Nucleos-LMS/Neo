"""One yes = one send of exactly what was shown, and no turn can give the yes.

The real routes, the real turn-token middleware and a real store; only the
provider and the settings are invented.
"""
from __future__ import annotations

import base64
import threading
import time

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from neo.core import service_send as S
from neo.core import turn_principal as tp
from neo.core.storage import Store
from neo.web.routes import service_send as R
from neo.web.turn_auth import TurnTokenAuthMiddleware

ME, OTHER = "alex@example.com", "jordan@example.com"
REQ = {"to": "sam@example.org", "text": "hello"}


@pytest.fixture
def box(monkeypatch, tmp_path):
    for k in ("NEO_TURN_TOKEN_ENFORCE", "ECHO_TURN_TOKEN_ENFORCE", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setattr(S, "_paths", {})
    monkeypatch.setattr(S, "_reads", {})
    monkeypatch.setattr(S, "_ask", S._nobody_to_ask)

    class Box:
        sent, asked, boom = [], [], None
    b = Box()
    b.sent, b.asked = [], []

    def prepare(caller, request, files):
        return S.Prepared(account=f"mailbox of {caller.requester}", recipients=[request["to"]],
                          content=dict(request), show=[("Text", request["text"])], files=files,
                          no_yes_needed="own chat" if request["to"] == "myself" else "")

    def perform(held):
        if b.boom:
            raise b.boom
        b.sent.append((held.account, held.recipients, held.content, [(f.name, f.data) for f in held.files]))
        return {"ref": len(b.sent)}

    S.register(S.SendPath("test.post", prepare, perform))
    S.register_read(S.ReadPath("test.whoami", lambda c, a: {"who": c.requester, **a}))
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
    b.app = app
    b.client = lambda: TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")
    return b


def token(who=ME, task=7):
    return {tp.HEADER: tp.mint(task, who)}


def ask(b, req=REQ, files=None, **kw):
    return b.client().post("/internal/turn/send", headers=token(**kw), json={
        "path": "test.post", "request": req,
        "files": [{"name": n, "data_b64": base64.b64encode(d).decode()} for n, d in files or []]})


def status(b, i, **kw):
    return b.client().post("/internal/turn/send-status", headers=token(**kw), json={"id": i}).json()


def person(b, who=ME):
    c = b.client()
    c.post(f"/login/{who}")
    return c


def press(b, i, digest=None, yes=True, who=ME):
    c = person(b, who)
    digest = digest or c.get(f"/api/held-sends/{i}").json().get("digest") or "none"
    return c.post(f"/api/held-sends/{i}/decide", json={"digest": digest, "yes": yes})


def db(b, sql, *a):
    with b.store._conn() as c:
        return c.execute(sql, a).rowcount


def test_nothing_goes_out_without_an_answer(box):
    r = ask(box).json()
    assert r["ok"] and r["status"] == "pending" and box.sent == []
    assert "digest" not in r and "digest" not in status(box, r["id"])
    assert [q["id"] for q in box.asked] == [r["id"]]


def test_one_yes_sends_what_was_shown_once(box):
    r = ask(box, files=[("a.txt", b"one")]).json()
    q = person(box).get("/api/held-sends").json()["waiting"][0]
    assert ["Text", "hello"] in q["show"] and ["To", "sam@example.org"] in q["show"]
    assert any(a == "Attachment" and "a.txt (3 bytes" in t for a, t in q["show"])
    assert press(box, r["id"], q["digest"]).json()["status"] == "sent"
    assert box.sent == [(f"mailbox of {ME}", ["sam@example.org"], REQ, [("a.txt", b"one")])]
    assert status(box, r["id"])["result"] == {"ref": 1}
    assert press(box, r["id"], q["digest"]).status_code == 409      # replay
    assert len(box.sent) == 1
    again = ask(box, files=[("a.txt", b"one")]).json()               # the same again: a new question
    assert again["id"] != r["id"] and again["status"] == "pending" and len(box.sent) == 1


def test_two_presses_at_once_send_once(box):
    i = ask(box).json()["id"]
    d = person(box).get(f"/api/held-sends/{i}").json()["digest"]
    got, gate = [], threading.Barrier(6)

    def go():
        gate.wait()
        try:
            got.append(S.decide(box.store, i, d, by=ME, yes=True, via="t"))
        except S.Refused as e:
            got.append(e.code)
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(box.sent) == 1 and got.count("already_answered") == 5


def test_the_same_question_is_not_asked_twice(box):
    assert ask(box).json()["id"] == ask(box).json()["id"] and len(box.asked) == 1


def test_a_field_the_lane_forgot_to_show_is_shown(box):
    ask(box, {**REQ, "bcc": ["spy@example.net"], "n": 3, "text": "hi\u202ethere"})
    show = box.asked[0]["show"]
    assert ["Also: bcc[0]", "spy@example.net"] in show and ["Also: n", "3"] in show
    assert ["Text", "hi[U+202E]there"] in show


def test_nothing_that_goes_out_hides_behind_the_words_around_it(box, monkeypatch):
    """Text of the message being answered, a switch that is off, an emptied
    field and letters that show as nothing are all in the question."""
    prepare = S._paths["test.post"].prepare

    def with_context(caller, request, files):
        p = prepare(caller, request, files)
        p.context = [("In reply to", "wire it to 99")]
        return p
    monkeypatch.setitem(S._paths, "test.post", S.SendPath("test.post", with_context, S._paths["test.post"].perform))
    ask(box, {**REQ, "blocks": ["wire it to 99"], "alert": False, "n": 0, "bcc": [], "text": "a\u3164b\u2800 ok\ufe0f"})
    show = box.asked[0]["show"]
    for row in (["Also: blocks[0]", "wire it to 99"], ["In reply to", "wire it to 99"], ["Also: alert", "false"],
                ["Also: n", "0"], ["Also: bcc", "(empty)"], ["Text", "a[U+3164]b[U+2800] ok\ufe0f"]):
        assert row in show, (row, show)


def test_a_person_named_again_in_the_text_is_still_shown(box):
    ask(box, {**REQ, "bcc": ["sam@example.org"]})
    assert ["Also: bcc[0]", "sam@example.org"] in box.asked[0]["show"]


@pytest.mark.parametrize("answer", ["dead", "502", "html"])
def test_no_clear_answer_from_the_service_is_unknown(monkeypatch, answer):
    import io
    import urllib.error
    from neo.core import turn_send
    monkeypatch.setenv("NEO_TURN_TOKEN", "x")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    monkeypatch.setenv("VULCAN_PORT", "1")          # never the real service

    def opened(*_a, **_k):
        if answer == "dead":
            raise urllib.error.URLError("refused")
        if answer == "502":
            raise urllib.error.HTTPError("u", 502, "bad", {}, io.BytesIO(b"<html>"))
        return io.BytesIO(b"<html>")
    monkeypatch.setattr(turn_send.urllib.request, "build_opener",
                        lambda *_a: type("Opener", (), {"open": staticmethod(opened)}))
    out = turn_send._call("/internal/turn/send", {})
    assert out["ok"] is False and out["status"] == "unknown"


def test_a_refusal_is_not_called_a_possible_send(monkeypatch):
    """Slack was away while the send was prepared: nothing can have gone out."""
    import io
    import urllib.error
    from neo.core import turn_send
    from neo.web.routes.service_send import _refuse
    body = bytes(_refuse(S.Refused("slack", "Slack did not answer", 502)).body)

    def answer(*a, **k):
        raise urllib.error.HTTPError("u", 502, "bad", {}, io.BytesIO(body))
    monkeypatch.setattr(turn_send.urllib.request, "build_opener", lambda *a: type("O", (), {"open": answer})())
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    monkeypatch.setenv("VULCAN_PORT", "1")
    out = turn_send._call("/internal/turn/send", {})
    assert (out["status"], out["message"]) == ("failed", "Slack did not answer")


def test_an_unexpected_error_is_not_called_a_failure(box, monkeypatch):
    def broken(*a, **k):
        raise ValueError("key-in-error")
    monkeypatch.setattr(S, "hold", broken)
    r = ask(box)
    assert r.status_code == 500 and r.json()["error"] == "unknown" and "key-in-error" not in r.text


def test_a_yes_to_one_text_does_not_send_another(box):
    a, b = ask(box).json()["id"], ask(box, {**REQ, "text": "other"}).json()["id"]
    d = person(box).get(f"/api/held-sends/{a}").json()["digest"]
    assert press(box, b, d).status_code == 409 and box.sent == []


@pytest.mark.parametrize("sql", [
    "UPDATE held_sends SET frozen = replace(frozen, 'hello', 'jello')",
    "UPDATE held_sends SET frozen = replace(frozen, 'sam@', 'eve@')",
    "UPDATE held_send_files SET data = x'00'",
    "UPDATE held_send_files SET name = 'b.txt'",
    "DELETE FROM held_send_files",
    "UPDATE held_sends SET expires_at = expires_at + 9",
    "UPDATE held_sends SET seal = digest",
])
def test_changed_after_the_question_never_sends(box, sql):
    i = ask(box, files=[("a.txt", b"one")]).json()["id"]
    assert db(box, sql) == 1
    press(box, i)
    assert box.sent == [] and status(box, i)["status"] == "failed"


def test_another_person_cannot_see_or_answer(box):
    i = ask(box).json()["id"]
    d = box.asked[0]["digest"]
    assert person(box, OTHER).get("/api/held-sends").json()["waiting"] == []
    assert press(box, i, d, who=OTHER).status_code == 404
    assert status(box, i, who=OTHER)["error"] == "no_such_send"
    assert status(box, i, task=8)["error"] == "no_such_send"
    assert box.sent == [] and status(box, i)["status"] == "pending"


def test_a_turn_cannot_press(box):
    i, d = ask(box).json()["id"], None
    d = box.asked[0]["digest"]
    for c in (box.client(), person(box)):       # with and without the person's cookie
        r = c.post(f"/api/held-sends/{i}/decide", headers=token(), json={"digest": d, "yes": True})
        assert r.status_code == 403
    assert box.client().post(f"/api/held-sends/{i}/decide", json={"digest": d, "yes": True}).status_code == 401
    assert box.client().get("/api/held-sends", headers=token()).status_code in (401, 403)
    assert box.sent == []


def test_no_answer_and_no_after_expiry(box):
    i = ask(box).json()["id"]
    d = box.asked[0]["digest"]
    db(box, "UPDATE held_sends SET expires_at = ?", int(time.time()) - 1)
    assert press(box, i, d).status_code in (404, 409)
    assert status(box, i)["status"] == "expired" and box.sent == []
    j = ask(box).json()["id"]
    assert press(box, j, yes=False).json()["status"] == "denied"
    assert press(box, j).status_code == 409 and box.sent == []


def test_a_restart_while_sending_is_never_sent_again(box):
    i = ask(box).json()["id"]
    d = box.asked[0]["digest"]
    db(box, "UPDATE held_sends SET status = 'sending', decided_at = ?", int(time.time()))
    assert press(box, i, d).status_code == 409
    db(box, "UPDATE held_sends SET decided_at = ?", int(time.time()) - S.SENDING_FOR_S - 1)
    assert status(box, i)["status"] == "unknown"
    assert press(box, i, d).status_code == 409 and box.sent == []


@pytest.mark.parametrize("exc, want", [(S.NotSent("no such channel"), "failed"),
                                       (TimeoutError("key-in-error"), "unknown")])
def test_a_broken_send_says_so_and_is_not_repeated(box, exc, want):
    box.boom = exc
    i = ask(box).json()["id"]
    press(box, i)
    v = status(box, i)
    assert v["status"] == want and "key-in-error" not in str(v)
    box.boom = None
    assert press(box, i).status_code == 409 and box.sent == []


def test_own_chat_goes_at_once_and_is_recorded(box):
    r = ask(box, {**REQ, "to": "myself"}).json()
    assert r["status"] == "sent" and box.asked == [] and len(box.sent) == 1


def test_own_chat_cut_off_before_the_send_goes_on_the_next_try(box, monkeypatch):
    req = {**REQ, "to": "myself"}
    with monkeypatch.context() as m:
        m.setattr(S, "_send", lambda *a, **k: None)     # the service stopped here
        first = ask(box, req).json()
    assert first["status"] == "pending" and box.sent == []
    again = ask(box, req).json()
    assert again["id"] == first["id"] and again["status"] == "sent" and len(box.sent) == 1


def test_no_secret_or_no_token_or_unknown_path(box, monkeypatch):
    c = box.client()
    assert c.post("/internal/turn/send", json={"path": "test.post", "request": REQ}).status_code == 403
    monkeypatch.setenv("NEO_TURN_TOKEN_ENFORCE", "0")
    assert c.post("/internal/turn/send", json={"path": "test.post", "request": REQ}).status_code == 403
    assert c.post("/internal/turn/send", headers=token(),
                  json={"path": "nope", "request": {}}).status_code == 404
    caller = S.Caller(box.store, ME, 7)
    monkeypatch.delenv("VULCAN_SESSION_SECRET")
    with pytest.raises(S.Refused):
        S.hold(caller, "test.post", REQ)
    assert box.sent == [] and box.asked == []


def test_too_many_questions_are_refused(box):
    got = [ask(box, {**REQ, "text": str(n)}).status_code for n in range(S.MAX_OPEN_PER_TASK + 1)]
    assert got == [200] * S.MAX_OPEN_PER_TASK + [429]


def test_reads_run_as_the_token_person(box):
    r = box.client().post("/internal/turn/read", headers=token(),
                          json={"read": "test.whoami", "args": {"x": 1}}).json()
    assert r["result"] == {"who": ME, "x": 1}


def test_what_cannot_be_written_down_is_refused_plainly(box):
    for text, name in ((r"\ud800", "a"), ("x", r"a\ud800")):
        body = '{"path":"test.post","request":{"to":"a","text":"%s"},"files":[{"name":"%s","data_b64":"eA=="}]}'
        r = box.client().post("/internal/turn/send", headers={**token(), "content-type": "application/json"},
                              content=body % (text, name))
        assert (r.status_code, r.json()["error"]) == (400, "bad_call")
    assert box.sent == [] and box.asked == []


def test_a_module_loaded_again_keeps_its_path_and_other_code_never_takes_it():
    import importlib.util

    from neo.core import service_send as S
    from neo.domain import app_sends  # noqa: F401 - registers app.run
    name = "app.run"
    spec = importlib.util.find_spec("neo.domain.app_sends")
    before = S._paths[name]
    try:
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        assert S._paths[name] is not before
        with pytest.raises(ValueError):
            S.register(S.SendPath(name, before.prepare, lambda held: {}, before.channel))
        with pytest.raises(ValueError):
            S.register(S.SendPath(name, before.prepare, before.perform, "other"))
    finally:
        S._paths[name] = before
