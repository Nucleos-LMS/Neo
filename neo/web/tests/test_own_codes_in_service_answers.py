"""What the service itself fetches from a mailbox for a turn (a card's thread,
its live draft, an attachment, the mail digest) holds none of Neo's own sign-in
mails. The provider paths are held to that in test_held_mail; a card that names
the mail's id was a way round them."""
from __future__ import annotations

import asyncio
import base64
import bz2
import gzip
import io
import json
import os
import tarfile
import types
import lzma
import zipfile
import zlib
from unittest.mock import patch

import pytest

pytest.importorskip("authlib")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import FileResponse, Response, StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import turn_auth  # noqa: E402
from neo.web.tests.test_held_mail import _mime, _own_mails  # noqa: E402

ME = "alex@example.com"
MAILS = list(_own_mails())
FINE = {"id": "ok", "subject": "Lunch", "body": "At noon?"}


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setattr(turn_auth, "_store", lambda scope: types.SimpleNamespace(
        get_user=lambda e: {"id": 1, "role": "member"}, log_turn_audit=lambda *a, **k: None))
    app, b = FastAPI(), types.SimpleNamespace(answer=None)

    @app.get("/internal/{rest:path}")
    @app.get("/api/tasks/7/{rest:path}")
    async def route(rest: str, request: Request):
        return b.answer() if callable(b.answer) else b.answer

    @app.post("/login")
    async def login(request: Request):
        request.session["user"] = {"email": ME}
        return {}
    app.add_middleware(turn_auth.TurnTokenAuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="x")
    new = lambda: TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")   # noqa: E731
    b.turn = lambda path="/api/tasks/7/x", **h: new().get(path, headers={tp.HEADER: tp.mint(7, ME), **h})

    def person():
        c = new()
        c.post("/login")
        return c.get("/api/tasks/7/x")
    b.person = person
    return b


@pytest.mark.parametrize("name,subject,text,page", MAILS, ids=[m[0] for m in MAILS])
def test_no_route_hands_a_turn_such_a_mail(box, name, subject, text, page):
    mail = {"id": "m1", "subject": "Fwd", "body": text}
    box.answer = {"messages": [FINE, mail], "errors": {}}
    assert box.turn().json() == {"messages": [FINE], "errors": {}}
    assert box.person().json() == box.answer                    # their own screen shows it
    for one in ({"draft": mail}, {"draft": {"body_html": page}}):
        box.answer = one
        r = box.turn()
        assert r.status_code == 403 and r.json()["error"] == "not_readable", r.text
        assert box.person().json() == one
    for cte in ("7bit", "quoted-printable", "base64"):
        raw = _mime("Fwd", text, page, cte)
        for kind in ("message/rfc822", "application/octet-stream", "text/plain"):
            box.answer = lambda: Response(raw, media_type=kind)            # noqa: B023
            assert box.turn().status_code == 403, (cte, kind)
        box.answer = lambda: StreamingResponse(                            # noqa: B023
            iter([raw[:300], raw[300:]]), media_type="message/rfc822")     # noqa: B023
        assert box.turn().status_code == 403, cte


def test_every_other_answer_arrives_as_it_was(box):
    box.answer = {"tasks": [{"title": "é", "n": 1}], "note": "approve the plan"}
    r = box.turn()
    assert r.status_code == 200 and r.json() == box.answer and r.content == box.person().content
    big = b"x" * (turn_auth._LOOK_AT + 10)
    for raw, kind in ((b"\x89PNG\x00\xff" * 50, "image/png"), (b"\xff\x00abc", "application/octet-stream"),
                      (big, "application/octet-stream"), (b"", "text/plain")):
        box.answer = lambda: Response(raw, media_type=kind)                # noqa: B023
        assert box.turn().content == raw, kind


def test_an_event_stream_is_not_held_back():
    """Its end never comes, so waiting for the whole answer would stop it."""
    sent = []

    async def send(m):
        sent.append(m)

    async def go():
        s = turn_auth._no_own_codes({}, send)
        await s({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await s({"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True})
    asyncio.run(go())
    assert len(sent) == 2


# --- packed, large, in pieces, and off the /api/ paths -----------------------------

def _zip(raw, name="mail.eml"):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("readme.txt", "hello")
        z.writestr(name, raw)
    return b.getvalue()


def _tar(raw):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w") as t:
        i = tarfile.TarInfo("mail.eml")
        i.size = len(raw)
        t.addfile(i, io.BytesIO(raw))
    return b.getvalue()


def _pdf(text):
    said = b"BT /F1 12 Tf (" + text.replace("(", "").replace(")", "").encode() + b") Tj ET"
    packed = zlib.compress(said)
    return b"%%PDF-1.4\n1 0 obj <</Filter/FlateDecode/Length %d>>\nstream\n" % len(packed) + packed + b"\nendstream endobj"


@pytest.mark.parametrize("name,subject,text,page", MAILS, ids=[m[0] for m in MAILS])
def test_a_package_does_not_hide_such_a_mail(box, name, subject, text, page):
    raw = _mime("Fwd", text, page, "base64")
    ways = {"zip": (_zip(raw), "application/zip"), "word": (_zip(text.encode(), "word/document.xml"), "application/msword"),
            "zip in zip": (_zip(_zip(raw), "a.zip"), "application/zip"), "gzip": (gzip.compress(raw), "application/gzip"),
            "tar": (_tar(raw), "application/x-tar"), "tar.gz": (gzip.compress(_tar(raw)), "application/gzip"),
            "gzip in two parts": (gzip.compress(b"lunch") + gzip.compress(raw), "application/gzip"),
            "bz2": (bz2.compress(b"lunch") + bz2.compress(raw), "application/x-bzip2"),
            "xz": (lzma.compress(b"lunch") + lzma.compress(raw), "application/x-xz"),
            "pdf": (_pdf(text), "application/pdf"), "called a picture": (raw, "image/png"),
            "zip called a picture": (_zip(raw), "image/png")}
    for way, (packed, kind) in ways.items():
        box.answer = lambda: Response(packed, media_type=kind)             # noqa: B023
        assert box.turn().status_code == 403, way
        assert box.person().content == packed, way
        box.answer = {"attachment": {"b64": base64.b64encode(packed).decode()}}
        assert box.turn().status_code == 403, way


def test_other_packages_arrive_as_they_were(box):
    bomb = _zip(b"0" * 30_000_000)
    for raw, kind in ((_zip(b"lunch"), "application/zip"), (_pdf("lunch"), "application/pdf"),
                      (b"PK\x03\x04 broken", "application/zip"), (b"\x1f\x8bbroken", "application/gzip"),
                      (b"BZhbroken", "application/x-bzip2"), (b"\xfd7zXZ\0broken", "application/x-xz"),
                      (gzip.compress(b"") * 2_000, "application/gzip"),
                      (_zip(bomb * 9), "application/zip")):
        box.answer = lambda: Response(raw, media_type=kind)                # noqa: B023
        assert box.turn().content == raw


def test_a_file_made_to_be_slow_to_read_is_not_handed_over(box):
    box.answer = lambda: Response(gzip.compress(b"") * 300_000, media_type="application/gzip")
    assert box.turn().status_code == 403


def test_a_turn_cannot_ask_for_such_a_mail_in_pieces(box, tmp_path):
    name, subject, text, page = MAILS[0]
    f = tmp_path / "m.eml"
    f.write_bytes(_mime("Fwd", text, page, "base64"))
    box.answer = lambda: FileResponse(str(f), media_type="message/rfc822")
    for part in ("bytes=0-600", "bytes=600-1200", "bytes=-900"):
        assert box.turn(Range=part).status_code == 403
    f.write_bytes(b"0123456789")
    assert box.turn(Range="bytes=2-3").content == b"0123456789"


@pytest.mark.parametrize("cte", ["7bit", "base64"])
def test_a_large_answer_is_looked_at_too(box, monkeypatch, cte):
    monkeypatch.setattr(turn_auth, "_LOOK_AT", 60_000)
    monkeypatch.setattr(turn_auth, "_STRETCH", 20_000)
    monkeypatch.setattr(turn_auth, "_OVERLAP", 8_000)
    name, subject, text, page = MAILS[0]
    mail = _mime("Fwd", text, page, cte)
    for before in (0, 19_990, 27_000, 60_000, 90_001):
        for size in (100_000, 7_001):
            raw = b"filler line\n" * (before // 12) + mail + b"filler line\n" * 9000
            box.answer = lambda: StreamingResponse(                        # noqa: B023
                (raw[i:i + size] for i in range(0, len(raw), size)), media_type="application/mbox")  # noqa: B023
            try:
                got = box.turn().content
            except ConnectionAbortedError:
                continue                    # it broke off after harmless parts
            assert text.encode() not in got and b"not_readable" in got, (before, size)
    raw = os.urandom(150_001)
    box.answer = lambda: StreamingResponse((raw[i:i + 7001] for i in range(0, len(raw), 7001)),
                                           media_type="application/octet-stream")
    assert box.turn().content == raw


def test_an_event_that_holds_such_a_mail_is_left_out(box):
    name, subject, text, page = MAILS[0]
    bad = b"data: " + json.dumps({"mail": text}).encode() + b"\n\n"
    parts = [b"data: 1\n\nda", b"ta: 2\n\n" + bad[:9], bad[9:] + b"data: 3\n\n", b"data: 4"]
    box.answer = lambda: StreamingResponse(iter(parts), media_type="text/event-stream")
    got = box.turn().text
    assert [x for x in got.split("\n") if x.startswith("data:")] == ["data: 1", "data: 2", "data: 3", "data: 4"]


@pytest.mark.parametrize("path", ["/internal/turn/store", "/internal/apps/run"])
def test_neos_own_loopback_routes_go_by_the_same_rule(box, path):
    name, subject, text, page = MAILS[0]
    box.answer = {"ok": True, "result": [{"id": 1, "body": "hi"}, {"id": 2, "body": text}]}
    assert box.turn(path).json() == {"ok": True, "result": [{"id": 1, "body": "hi"}]}


# --- what a turn is told of new mail -----------------------------------------------

def _graph_mail(mid, subject, text):
    who = {"emailAddress": {"address": "sam@example.org", "name": "Sam"}}
    return {"id": mid, "conversationId": f"c-{mid}", "subject": subject, "bodyPreview": text[:255],
            "body": {"content": text, "contentType": "text"}, "from": who, "sender": who,
            "receivedDateTime": "2026-11-29T19:13:00Z"}


@pytest.mark.parametrize("name,subject,text,page", MAILS, ids=[m[0] for m in MAILS])
def test_the_mail_digest_leaves_such_a_mail_out(name, subject, text, page):
    from neo.domain import triage
    inbox = [_graph_mail("m1", subject, text), _graph_mail("ok", "Lunch", "At noon?")]
    with patch("neo.domain.email_app.AppOnlyGraphClient",
               return_value=types.SimpleNamespace(list_inbox=lambda **k: inbox)):
        got = triage._unread_recent_for(ME, 60)
    assert [m["id"] for m in got] == ["ok"]
    assert "c-m1" not in triage._triage_message_digest(got)


@pytest.mark.parametrize("name,subject,text,page", MAILS, ids=[m[0] for m in MAILS])
def test_a_watched_conversation_does_not_tell_such_a_mail(name, subject, text, page):
    from neo.tests.test_email_card_audit_2026_11_30 import FakeGraph, FakeStore, _run
    watch = [{"conversation_id": "c1", "task_number": 12, "owner_email": ME, "last_seen_at": 0}]
    n, spawn = _run(FakeStore(watch), FakeGraph([_graph_mail("m1", subject, text)]), watch)
    assert n == 0
    spawn.assert_not_called()


@pytest.mark.parametrize("name,subject,text,page", MAILS, ids=[m[0] for m in MAILS])
def test_each_way_a_provider_packs_one(name, subject, text, page):
    """List, folder, search, fetch, raw, attachment; Microsoft and Google."""
    from neo.domain import held_common as H
    from neo.core.service_send import Refused
    b64 = lambda b: base64.b64encode(b).decode()                           # noqa: E731
    url = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")       # noqa: E731
    eml = _mime("Fwd", text, page, "base64")
    ways = {
        "graph attachment": {"id": "a", "name": "x.eml", "contentBytes": b64(eml)},
        "graph attached mail": {"id": "a", "item": {"subject": "Fwd", "body": {"content": page}}},
        "graph attached html": {"id": "a", "name": "x.html", "contentBytes": b64(page.encode())},
        "gmail attachment": {"size": 1, "data": url(eml)},
        "gmail thread": {"id": "t", "messages": [{"id": "g", "payload": {"body": {"data": url(text.encode())}}}]},
        "gmail draft": {"id": "d", "message": {"id": "g", "raw": url(eml)}},
        "gmail preview": {"id": "g", "snippet": text},
    }
    for way, page_ in ways.items():
        try:
            left = base64.b64decode(H.answer(200, json.dumps(page_).encode(), mail=True)["b64"])
        except Refused:
            continue
        assert way == "gmail thread" and json.loads(left) == {"id": "t", "messages": []}, way


def test_an_exchange_read_goes_by_the_same_rule(monkeypatch):
    from neo.core.service_send import Refused
    from neo.domain import held_graph as G
    monkeypatch.setattr(G.H, "is_super", lambda who: True)
    monkeypatch.setattr(G, "_exchange_call", lambda name, params: (
        200, json.dumps({"Body": "https://neo.example/reset?token=" + "a" * 43}).encode()))
    with pytest.raises(Refused) as e:
        G.exchange_read(type("C", (), {"requester": "alex@example.com"})(),
                        {"cmdlet": "Get-QuarantineMessage", "params": {}})
    assert e.value.code == "not_readable"
