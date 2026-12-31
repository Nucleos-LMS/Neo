"""An approval link in a mailbox or chat a turn reads is not a yes by itself."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import approvals  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.web.routes import approvals as routes  # noqa: E402

ASKED, OTHER, BOSS = "ann@example.com", "ben@example.com", "boss@example.com"


@pytest.fixture
def w(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    store = Store.system(db, reason="test")
    for who in (ASKED, OTHER, BOSS):
        store.upsert_user(who, name=who)
    store.set_user_role(BOSS, "super_admin")
    monkeypatch.setattr(routes, "_store", lambda S: store)
    from neo.domain import org_people
    monkeypatch.setattr(org_people, "_db_path", lambda db_=None: str(db))
    from neo.core import identity
    monkeypatch.setattr(identity, "resolve_identity",
                        lambda *, email=None, slack_user_id=None, store=None: email)
    app = FastAPI()
    routes.register_router(app)

    @app.get("/as/{who}")
    def sign_in(who: str, request: Request, turn: int = 0):
        request.session["user"] = {"email": who, **({"_turn_token": turn} if turn else {})}
        return {}
    app.add_middleware(SessionMiddleware, secret_key="invented")

    def hold(owner, kind="reply"):
        rid, now = f"req-{owner}-{kind}", int(time.time())
        if kind == "reply":
            store.create_pending_approval(request_id=rid, channel_id="C1", thread_ts="1",
                                          requester_id="x", owner_id=owner, request_text="q",
                                          held_reply="r", now=now)
            return approvals.mint_token(rid), lambda: store.get_pending_approval(rid)["status"]
        store.create_pending_email_send(request_id=rid, channel_id="C1", thread_ts=None, to=["z@example.org"],
                                        cc=[], bcc=[], subject="s", body="b", reply_message_id="m",
                                        web_link="", requester="x", owner=owner, now=now)
        return approvals.mint_token(rid), lambda: store.get_pending_email_send(rid)["status"]
    return TestClient(app, base_url="https://neo.example.com", follow_redirects=False), hold


@pytest.mark.parametrize("kind", ["reply", "mail"])
@pytest.mark.parametrize("path,status", [("approve", "approved"), ("deny", "denied")])
def test_only_the_signed_in_person_who_was_asked(w, kind, path, status):
    c, hold = w
    token, now = hold(ASKED, kind)
    for sign_in in (None, f"/as/{OTHER}", f"/as/{BOSS}", f"/as/{ASKED}?turn=7"):
        c.cookies.clear()
        if sign_in:
            c.get(sign_in)
        for call in (c.get, c.post):
            r = call(f"/{path}/{token}")
            assert r.status_code == 303 or "Not yours to answer" in r.text
            assert "<form" not in r.text
        assert now() == "pending"
    c.cookies.clear()
    c.get(f"/as/{ASKED}")
    assert "<form" in c.get(f"/{path}/{token}").text and now() == "pending"
    c.post(f"/{path}/{token}")
    assert now() == status


def test_a_signed_out_person_comes_back_to_the_link(w):
    c, hold = w
    token, _ = hold(ASKED)
    assert c.get(f"/approve/{token}").headers["location"] == f"/login?next=%2Fapprove%2F{token}"


def test_a_record_that_names_nobody_needs_a_super_admin(w):
    c, hold = w
    token, now = hold("owner")
    c.get(f"/as/{OTHER}")
    c.post(f"/approve/{token}")
    assert now() == "pending"
    c.get(f"/as/{BOSS}")
    c.post(f"/approve/{token}")
    assert now() == "approved"


@pytest.mark.parametrize("who,status", [(BOSS, "approved"), (OTHER, "pending")])
def test_a_second_owner_who_got_the_link_may_answer(w, who, status):
    """The record holds one Slack id; every super admin was sent the link."""
    c, hold = w
    token, now = hold("U0FIRST")
    c.get(f"/as/{who}")
    c.post(f"/approve/{token}")
    assert now() == status
