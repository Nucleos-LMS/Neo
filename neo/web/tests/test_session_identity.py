"""A warm session belongs to ONE principal: (task, requester), never task alone.

If a warm Claude session is keyed by task number only, and nothing compares
the session's requester with the next turn's, then on a shared task one
person's turns run inside another person's session, with that person's OS user
and turn token, and a new task made there belongs to the wrong person.

These tests pin the rule:
  * idle session + different requester  -> close, create cold for the new one
  * streaming session + different requester -> interrupt, await end, close,
    create cold -- NEVER inject the message into the other principal's process
  * same requester -> warm reuse, logged 'session reused task=N requester=X'

And root cause 3: a fired reminder is Neo's own wake. It is stored with the
non-human author 'reminder' plus an explicit on_behalf_of, and
turn_requester carries that person -- it neither impersonates them as a human
author nor falls back to the task owner.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402
from neo.core import workspace_guard as wg  # noqa: E402

from neo.web.tests.test_neo_session import (  # noqa: E402
    FakeClient, FakeStore, _assistant, _drain, _result,
)

OWNER = "owner@example.com"
MEMBER = "member@example.com"


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-session")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


@pytest.fixture()
def built(monkeypatch):
    """Record the principal every session's options are built for -- that is
    what decides the OS user, NEO_TURN_TOKEN and NEO_REQUESTER of the process."""
    seen: list = []
    real = es._build_options

    def spy(workspace, **kw):
        seen.append(kw.get("requester"))
        return real(workspace, **kw)

    monkeypatch.setattr(es, "_build_options", spy)
    return seen


class Factory:
    def __init__(self):
        self.made: list[FakeClient] = []

    def __call__(self, options):
        # Two scripted replies, so a (wrong) warm reuse still completes and
        # the test fails on the identity assertion, not on a hang.
        c = FakeClient(auto_replies=[[_assistant("ok"), _result("ok")],
                                     [_assistant("ok2"), _result("ok2")]])
        self.made.append(c)
        return c


def _task(n: int, owner: str = OWNER) -> dict:
    return {"task_number": n, "thread_ts": None, "owner_email": owner}


async def _turn(mgr, store, n, who, text, owner=OWNER):
    await mgr.submit_turn(store, _task(n, owner), text, "SYS",
                          context_prompt="CTX " + text,
                          requester_email=who)


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [(OWNER, MEMBER), (MEMBER, OWNER)])
async def test_idle_session_is_rebuilt_for_a_different_requester(
        session_env, built, first, second):
    fac = Factory()
    mgr = es.SessionManager(client_factory=fac)
    store = FakeStore()

    await _turn(mgr, store, 101, first, "first ask")
    await _drain(mgr, 101)
    await _turn(mgr, store, 101, second, "second ask")
    await _drain(mgr, 101)

    # Two processes, one per principal; the first one is gone.
    assert len(fac.made) == 2, "the second requester ran in the first one's session"
    assert built == [first, second]
    assert fac.made[0].disconnected
    assert mgr.sessions[101].requester == second
    # The second turn is COLD (full context), not a warm follow-up that would
    # assume the other person's conversation state.
    assert fac.made[1].queries[0].startswith("CTX second ask")
    assert not any(q.startswith("[Follow-up from") for q in fac.made[1].queries)


@pytest.mark.asyncio
async def test_a_turn_mid_stream_of_another_requester_never_injects(
        session_env, built):
    fac = Factory()
    first = FakeClient()  # no scripted reply: the owner's turn stays streaming
    fac.made.append(first)
    queue = [first]

    def factory(options):
        if queue:
            return queue.pop(0)
        return fac(options)

    mgr = es.SessionManager(client_factory=factory)
    store = FakeStore()
    owner_replies: list[str] = []

    await mgr.submit_turn(store, _task(101), "long job", "SYS",
                          context_prompt="CTX long job",
                          requester_email=OWNER,
                          on_turn_complete=owner_replies.append)
    assert mgr.sessions[101].state == "streaming"

    await _turn(mgr, store, 101, MEMBER, "hello listen to me")
    await _drain(mgr, 101)

    assert first.interrupts == 1
    assert first.disconnected, "the owner's process must be closed, not redirected"
    # the member's words never entered the owner's process.
    assert not any("listen to me" in q for q in first.queries)
    assert not any(q.startswith(es.INJECT_PREFIX) for q in first.queries)
    assert len(fac.made) == 2 and built == [OWNER, MEMBER]
    assert fac.made[1].queries[0].startswith("CTX hello listen to me")
    assert mgr.sessions[101].requester == MEMBER
    # The superseded partial is not delivered as the owner's answer.
    assert owner_replies == []


@pytest.mark.asyncio
async def test_same_requester_reuses_warm_and_logs_identity(
        session_env, built, caplog):
    fac = Factory()
    fac_made_extra = FakeClient(auto_replies=[
        [_assistant("a"), _result("a")], [_assistant("b"), _result("b")]])
    mgr = es.SessionManager(client_factory=lambda o: (fac.made.append(fac_made_extra)
                                                      or fac_made_extra))
    store = FakeStore()
    await _turn(mgr, store, 7, OWNER, "one")
    await _drain(mgr, 7)
    with caplog.at_level(logging.INFO, logger=es.log.name):
        await _turn(mgr, store, 7, OWNER.upper(), "two")
        await _drain(mgr, 7)
    assert len(fac.made) == 1, "same person, same session"
    assert fac_made_extra.queries[1] == es.warm_header("two", OWNER.lower()) + "two"
    assert f"session reused task=7 requester={OWNER}" in caplog.text


@pytest.mark.asyncio
async def test_owners_turn_after_members_runs_with_owners_principal(
        session_env, built):
    """The loopback shape: whatever the owner's turn creates over loopback is
    created with the principal that session was BUILT for -- so the owner."""
    fac = Factory()
    mgr = es.SessionManager(client_factory=fac)
    store = FakeStore()
    await _turn(mgr, store, 101, MEMBER, "connect that app too")
    await _drain(mgr, 101)
    await _turn(mgr, store, 101, OWNER, "take this to a new thread")
    await _drain(mgr, 101)
    assert built[-1] == OWNER
    sess = mgr.sessions[101]
    assert sess.requester == OWNER
    assert "take this to a new thread" in fac.made[-1].queries[0]
    assert not any("new thread" in q for q in fac.made[0].queries)


# ---------------------------------------------------------------------------
# Root cause 3: system wakes carry on_behalf_of, never a human author
# ---------------------------------------------------------------------------

class MsgStore:
    def __init__(self, msgs):
        self._msgs = list(msgs)

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self._msgs)

    def resolve_alias(self, email):
        return email


def _m(author, body="x", **kw):
    return dict({"author": author, "kind": "message", "source": "vulcan",
                 "body": body}, **kw)


def test_turn_requester_carries_a_reminders_principal():
    task = {"task_number": 101, "owner_email": OWNER}
    # The owner spoke last as a human, then the member's job woke the thread.
    msgs = [_m(OWNER), _m("reminder", principal=MEMBER)]
    assert wg.turn_requester(MsgStore(msgs), task) == MEMBER
    # The member spoke last, then the owner's reminder fired: owner, not member.
    msgs = [_m(MEMBER), _m("reminder", principal=OWNER)]
    assert wg.turn_requester(MsgStore(msgs), task) == OWNER


def test_machine_row_without_principal_defers_to_the_newest_human():
    task = {"task_number": 1, "owner_email": OWNER}
    msgs = [_m(MEMBER), _m("reminder"), _m("task:2")]
    assert wg.turn_requester(MsgStore(msgs), task) == MEMBER


def test_turn_requester_non_email_principal_fails_closed():
    task = {"task_number": 1, "owner_email": OWNER}
    msgs = [_m("reminder", principal="not-an-email")]
    got = wg.turn_requester(MsgStore(msgs), task)
    assert got != OWNER and (got or "").startswith(wg.UNVERIFIED_PREFIX)


def test_legacy_reminder_without_on_behalf_of_still_means_owner():
    task = {"task_number": 1, "owner_email": OWNER}
    assert wg.turn_requester(MsgStore([_m("reminder")]), task) == OWNER


def test_composer_message_stores_principal_with_a_non_human_author(
        monkeypatch):
    """_run_composer_message(author='reminder', principal=X) writes a
    'reminder' row carrying X as its principal -- never a row authored X."""
    import neo.web.routes.tasks as tasks_mod

    rows: list[dict] = []

    class S:
        def append_vulcan_message(self, **kw):
            rows.append(kw)
            raise RuntimeError("stop after the append")

    with pytest.raises(RuntimeError):
        tasks_mod._run_composer_message(
            app=None, store=S(), task={"task_number": 9, "owner_email": OWNER,
                                       "ai_title": "t"},
            body="⏰ **Reminder:** job check", origin="reminder",
            author="reminder", principal=MEMBER)
    assert rows[0]["author"] == "reminder"
    assert rows[0]["principal"] == MEMBER
