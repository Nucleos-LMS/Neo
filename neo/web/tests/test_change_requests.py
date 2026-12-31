"""A member's ask for a change to Neo has to GO somewhere.

These pin that path: FILE the request, TELL the super admins
when it is filed (not when a branch appears — a guarded turn never gets
there), and let the requester see and manage their own.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402

MEMBER_A = "member_a@example.com"
BOB = "bob@example.com"
ALEX = "alex@example.com"


@pytest.fixture()
def store(tmp_path):
    db = tmp_path / "state.db"
    st = storage.Store(db)
    st.add_invited_user(email=MEMBER_A, role="member")
    st.add_invited_user(email=BOB, role="member")
    st.add_invited_user(email=ALEX, role="owner", allow_external_elevated=True)
    st.db_path = db
    return st


# --------------------------------------------------------------------------- #
# Filing: the row exists AND the super admins hear about it NOW
# --------------------------------------------------------------------------- #

def test_filing_records_the_request_and_notifies_every_super_admin(
        store, monkeypatch):
    from neo.core import self_improve

    told = []
    monkeypatch.setattr(self_improve, "super_admin_emails",
                        lambda s: [ALEX, "second@example.com"])
    monkeypatch.setattr(
        "neo.core.notify_user.notify_change_request_filed",
        lambda s, **kw: told.append(kw) or "slack")

    out = self_improve.file_and_notify(
        store, requester_email=MEMBER_A, task_number=None,
        summary="Open Tasks by default",
        details="Add a per-user launch tab setting, default tasks.")

    row = store.get_change_request(out["request_id"])
    assert row["requester_id"] == MEMBER_A
    assert row["status"] == "filed"
    assert row["summary"] == "Open Tasks by default"
    # BOTH super admins, at filing time — the old code only ever notified
    # from neo_promote.py, i.e. after a branch was pushed.
    assert [t["to_email"] for t in told] == [ALEX, "second@example.com"]
    assert told[0]["requester"] == MEMBER_A
    assert told[0]["request_id"] == out["request_id"]
    assert out["notified"][0]["via"] == "slack"


def test_filing_still_records_when_notification_fails(store, monkeypatch):
    """A dead Slack/mail channel must not lose the request."""
    from neo.core import self_improve

    monkeypatch.setattr(self_improve, "super_admin_emails", lambda s: [ALEX])
    monkeypatch.setattr("neo.core.notify_user.notify_change_request_filed",
                        lambda s, **kw: (_ for _ in ()).throw(RuntimeError("down")))

    out = self_improve.file_and_notify(store, requester_email=MEMBER_A,
                                       summary="x", details="y")
    assert store.get_change_request(out["request_id"])["status"] == "filed"
    assert out["notified"] == []


def test_super_admin_emails_is_role_derived_not_hardcoded(store):
    """Alex is a ROLE, not a name (his governance model)."""
    from neo.core import self_improve

    assert self_improve.super_admin_emails(store) == [ALEX]
    store.set_user_role(BOB, "super_admin")
    assert sorted(self_improve.super_admin_emails(store)) == sorted([BOB, ALEX])


def test_the_filing_cli_is_runnable_and_prints_the_id(store, monkeypatch,
                                                      capsys):
    """The guard's block message tells the model to run this exact command;
    if the CLI does not exist the instruction is a dead end."""
    import json as _json

    from neo.core import self_improve

    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda s: [])
    rc = self_improve._cli(["file", "--requester", MEMBER_A, "--task", "2961",
                            "--summary", "Open Tasks by default",
                            "--details", "because"])
    assert rc == 0
    out = _json.loads(capsys.readouterr().out.strip())
    assert out["request_id"].startswith("chg_")


# --------------------------------------------------------------------------- #
# The requester's own surface: list / edit / withdraw
# --------------------------------------------------------------------------- #

class _Req:
    """Minimal Starlette-shaped request: session + app.state.store."""

    def __init__(self, store, email, body=None):
        self.session = {"user": {"email": email}} if email else {}
        self._body = body or {}
        self.app = type("A", (), {"state": type("S", (), {"store": store})()})()

    async def json(self):
        return self._body


def _file(store, requester, summary="s", details="d"):
    from neo.core import self_improve

    return self_improve.file_change_request(
        store, requester_id=requester, channel_id="web", thread_ts="",
        summary=summary, details=details)


@pytest.fixture()
def routes(monkeypatch):
    from neo.web.routes import selfmod as mod

    monkeypatch.setattr(mod, "_is_admin", lambda email: email == ALEX)
    return mod


@pytest.mark.asyncio
async def test_a_requester_sees_only_their_own_and_an_admin_sees_all(
        store, routes):
    mine = _file(store, MEMBER_A, "mine")
    theirs = _file(store, BOB, "theirs")

    got = await routes.cr_list(_Req(store, MEMBER_A))
    assert [r["request_id"] for r in got["requests"]] == [mine]
    assert got["can_review"] is False

    got = await routes.cr_list(_Req(store, ALEX))
    assert {r["request_id"] for r in got["requests"]} == {mine, theirs}
    assert got["can_review"] is True


@pytest.mark.asyncio
async def test_unauthenticated_gets_401_not_someone_elses_list(store, routes):
    _file(store, MEMBER_A)
    resp = await routes.cr_list(_Req(store, None))
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_requester_can_edit_and_withdraw_their_own(store, routes):
    rid = _file(store, MEMBER_A, "first wording")

    resp = await routes.cr_edit(rid, _Req(store, MEMBER_A, {
        "summary": "clearer wording", "details": "more detail"}))
    assert resp["request"]["summary"] == "clearer wording"
    assert store.get_change_request(rid)["details"] == "more detail"

    assert (await routes.cr_withdraw(rid, _Req(store, MEMBER_A)))["ok"] is True
    row = store.get_change_request(rid)
    assert row["status"] == "withdrawn"
    assert MEMBER_A in row["result"]


@pytest.mark.asyncio
async def test_one_member_cannot_touch_anothers_request(store, routes):
    rid = _file(store, MEMBER_A, "member_a's")
    for call in (routes.cr_edit(rid, _Req(store, BOB, {"summary": "hijack"})),
                 routes.cr_withdraw(rid, _Req(store, BOB))):
        resp = await call
        assert resp.status_code == 403
    assert store.get_change_request(rid)["summary"] == "member_a's"
    assert store.get_change_request(rid)["status"] == "filed"


@pytest.mark.asyncio
async def test_a_settled_request_is_no_longer_editable(store, routes):
    rid = _file(store, MEMBER_A)
    store.update_change_request(rid, status="done", result="shipped")
    for call in (routes.cr_edit(rid, _Req(store, MEMBER_A, {"summary": "no"})),
                 routes.cr_withdraw(rid, _Req(store, MEMBER_A))):
        resp = await call
        assert resp.status_code == 409


# --------------------------------------------------------------------------- #
# The review side stays super-admin-only — the gate that DID hold
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_decline_and_build_are_super_admin_only(store, routes):
    rid = _file(store, MEMBER_A)
    for call in (routes.cr_decline(rid, _Req(store, MEMBER_A, {"reason": "no"})),
                 routes.cr_build(rid, _Req(store, MEMBER_A))):
        resp = await call
        assert resp.status_code == 403
    assert store.get_change_request(rid)["status"] == "filed"


@pytest.mark.asyncio
async def test_a_super_admin_can_decline_with_a_reason(store, routes):
    rid = _file(store, MEMBER_A)
    assert (await routes.cr_decline(
        rid, _Req(store, ALEX, {"reason": "conflicts with the roadmap"})))["ok"]
    row = store.get_change_request(rid)
    assert row["status"] == "declined"
    assert "conflicts with the roadmap" in row["result"]


@pytest.mark.asyncio
async def test_build_hands_it_to_echo_as_a_task_the_admin_owns(
        store, routes, monkeypatch):
    """The build task must be owned by the APPROVING SUPER ADMIN, or the turn
    Neo runs would itself be guarded and could not cut the branch."""
    rid = _file(store, MEMBER_A, "Open Tasks by default")
    seen = {}
    monkeypatch.setattr(
        "neo.web.routes.tasks._run_composer_message",
        lambda **kw: seen.update(kw))

    out = await routes.cr_build(rid, _Req(store, ALEX))
    assert out["ok"] is True
    task = store.get_task(out["task_number"])
    assert task["owner_email"] == ALEX
    assert seen["author"] == ALEX
    assert "Open Tasks by default" in seen["body"]
    assert "selfmod_worktree.sh" in seen["body"]      # the safe build recipe
    assert "Do not promote yourself" in seen["body"]  # approval stays a tap
    row = store.get_change_request(rid)
    assert row["status"] == "building"
    assert f"#{out['task_number']}" in row["result"]


# --------------------------------------------------------------------------- #
# Slack-filed requests show a person, not "U0ALICEEXMP"
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_a_historic_slack_id_requester_renders_as_their_email(
        store, routes, monkeypatch):
    from neo.channels.slack import slack_api

    monkeypatch.setattr(slack_api, "user_email",
                        lambda uid: MEMBER_A if uid == "U0ALICEEXMP" else None)
    _file(store, "U0ALICEEXMP", "slack-filed")
    _file(store, "UNKNOWN0001", "unresolvable")
    _file(store, BOB, "web-filed")

    got = await routes.cr_list(_Req(store, ALEX))
    by = {r["summary"]: r for r in got["requests"]}
    assert by["slack-filed"]["requester_id"] == MEMBER_A
    assert by["slack-filed"]["requester_slack_id"] == "U0ALICEEXMP"
    assert by["unresolvable"]["requester_id"] == "UNKNOWN0001"   # left as-is
    assert by["web-filed"]["requester_id"] == BOB


@pytest.mark.asyncio
async def test_a_slack_lookup_failure_never_breaks_the_list(
        store, routes, monkeypatch):
    from neo.channels.slack import slack_api

    def boom(uid):
        raise RuntimeError("slack down")
    monkeypatch.setattr(slack_api, "user_email", boom)
    _file(store, "U0ALICEEXMP", "slack-filed")
    got = await routes.cr_list(_Req(store, ALEX))
    assert got["requests"][0]["requester_id"] == "U0ALICEEXMP"


def test_the_slack_tool_files_under_the_requesters_email(store, monkeypatch):
    from neo.core import self_improve

    monkeypatch.setattr(self_improve, "_slack_uid_to_email",
                        lambda uid: MEMBER_A if uid == "U0ALICEEXMP" else None)
    mentioned = []
    monkeypatch.setattr(self_improve, "_notify_owner",
                        lambda c, **kw: mentioned.append(kw["requester_id"]))
    self_improve._improve_myself_handler(
        summary="fix it", details="d", client=object(), store=store,
        event={"user": "U0ALICEEXMP", "channel": "D1", "ts": "1.0"})
    rows = store.list_change_requests(requester=MEMBER_A)
    assert [r["summary"] for r in rows] == ["fix it"]
    assert mentioned == ["U0ALICEEXMP"]     # the Slack @mention keeps the id
