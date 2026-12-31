"""Tests for the email channel processor (neo/channels/email_channel.py).

Mocks the Graph client (a fake with reply_to_message capture) and the brain
(a stub run() returning a canned final_text), plus forces email_addressing's
LLM path offline so the not-named cc case deterministically stays silent.

Proves (current policy: internal/approved-domain requesters with a
"share" verdict get Neo's reply AUTO-SENT with a Slack FYI to the owner —
Alex is not a gate for other users' asks. "ask_owner" still parks for the
owner's approval; "block" still sends nothing):
  - named internal email -> reply auto-sent in-thread + Slack FYI, no pending row
  - cc-not-named email -> skipped (no reply)
  - sensitive reply (ask_owner) -> held for send-approval (no reply sent)
  - block verdict -> NO email sent (no refusal email), no approval row
  - owner request -> "share" short-circuit, auto-sent like any internal requester
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest


from neo.channels import email_channel as EC  # noqa: E402


# ---- fakes ---------------------------------------------------------------

class FakeGraph:
    def __init__(self):
        self.replies: list[tuple[str, str]] = []
        self.reply_alls: list[tuple[str, str]] = []
        self.sent: list[dict] = []

    def reply_to_message(self, message_id, *, body_html):
        self.replies.append((message_id, body_html))

    def reply_all_to_message(self, message_id, *, body_html, cc=None, to=None, attachments=None):
        # Auto-send must use THIS (the whole thread hears the answer) — /reply
        # went sender-only and dropped the group.
        # A NARROWED `to` rewrites the recipient set to those addresses, so it
        # reaches one person and the group hears nothing: that is a private
        # reply, and it is recorded as one (the confirm mail has addressed the
        # requester this way).
        if to:
            self.replies.append((message_id, body_html))
            return
        self.reply_alls.append((message_id, body_html))

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
        self.sent.append({"to": to, "subject": subject, "body": body_html})


class FakeSlack:
    """Captures chat.postMessage; returns a parent ts so the channel can thread
    the full-draft reply under the top-level approval message."""

    def __init__(self, post_ts="1700000000.000100"):
        self.posts: list[dict] = []
        self._ts = post_ts

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": self._ts, "channel": kwargs.get("channel")}


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


@dataclass
class FakeResult:
    final_text: str = ""
    session_id: str = "sess-1"
    error: str | None = None


def _brain(text="Sure, here's the answer. Best,\n\nOwner"):
    def run(**kwargs):
        return FakeResult(final_text=text)
    return run


def _msg(*, mid="m1", subject="Q3 numbers", body="hi", frm="bob@example.com",
         to=None, cc=None, is_draft=False):
    return {
        "id": mid,
        "conversationId": f"conv-{mid}",
        "internetMessageId": f"<{mid}@x>",
        "subject": subject,
        "body": {"contentType": "text", "content": body},
        "from": {"emailAddress": {"address": frm}},
        "internetMessageHeaders": [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
        "toRecipients": [{"emailAddress": {"address": a}} for a in (to or [])],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])],
        "isDraft": is_draft,
    }


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    # Force the addressing LLM path offline (deterministic silence when not named).
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", "echo@example.com")
    # Isolate connections identity registry to a temp dir (unknown senders
    # resolve to themselves; nobody is the primary user, so requester != owner).
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setattr(EC, "WORKSPACE_BASE", tmp_path / "ws")


ECHO = {"echo@example.com"}


def test_named_email_is_auto_sent_for_internal_requester(store):
    g = FakeGraph()
    slack = FakeSlack()
    msg = _msg(body="Neo, can you pull the Q3 revenue summary?",
               cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=_brain(),
                             echo_addrs=ECHO, slack=slack)
    # Policy: internal requester + "share" verdict -> reply sent
    # in-thread immediately. NOBODY else is notified (no owner DM); the
    # exchange is mirrored into the requester's own email-thread task.
    assert res.action == "sent"
    # …and as REPLY-ALL: the whole thread hears the answer, not just the sender.
    assert len(g.reply_alls) == 1
    assert g.replies == []
    assert slack.posts == []
    with store._conn() as c:
        n = c.execute(
            "SELECT COUNT(*) FROM pending_email_sends WHERE status='pending'"
        ).fetchone()[0]
        t = c.execute(
            "SELECT COUNT(*) FROM tasks WHERE thread_ts LIKE 'email-%'"
        ).fetchone()[0]
    assert n == 0
    assert t == 1


def test_brain_turn_carries_task_number(store):
    """The email turn must reach the brain WITH its task number.

    runner.run() mints NEO_TURN_TOKEN off task_number; without it the turn
    is TOKENLESS — tools/neo_turn_store.py answers every search with
    "REFUSED: not inside a Neo turn" and the loopback APIs reject it, so an
    emailed "get this into the right thread" ask can neither find nor post
    into any task. The number must
    be the SAME deterministic email-thread task the report/confirm paths use.
    """
    captured = {}

    def run(**kwargs):
        captured.update(kwargs)
        return FakeResult(final_text="Done. Best,\n\nOwner")

    g = FakeGraph()
    msg = _msg(body="Neo, can you pull the Q3 revenue summary?",
               cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=run,
                             echo_addrs=ECHO, slack=FakeSlack())
    assert res.action == "sent"
    tn = captured.get("task_number")
    assert tn, "brain ran without task_number -> tokenless email turn"
    with store._conn() as c:
        row = c.execute(
            "SELECT task_number FROM tasks WHERE thread_ts = ?",
            (f"email-{msg['conversationId']}",),
        ).fetchone()
    assert row and row[0] == tn
    # requester flows alongside, so the minted token names who is asking
    assert captured.get("requester_email") == "bob@example.com"


def test_brain_runs_without_store_has_no_task_number():
    """No store (no task rows) must stay a working, tokenless-by-design turn —
    the pre-turn task resolve cannot become a new crash path."""
    captured = {}

    def run(**kwargs):
        captured.update(kwargs)
        return FakeResult(final_text="")

    g = FakeGraph()
    msg = _msg(body="Neo, ping?", cc=["echo@example.com"])
    EC.process_message(msg, graph=g, store=None, run_brain=run, echo_addrs=ECHO)
    assert captured.get("task_number") is None


def test_cc_not_named_is_skipped():
    g = FakeGraph()
    # cc'd for awareness, no name, offline classifier -> silent.
    msg = _msg(body="Team, please review the deck before Friday.",
               to=["member_a@example.com"], cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=None, run_brain=_brain(),
                             echo_addrs=ECHO)
    assert res.action == "skipped"
    assert g.replies == []


def test_sensitive_reply_is_held(monkeypatch, store):
    g = FakeGraph()
    slack = FakeSlack()
    # Reply text carries a Tier-2 term but no hard-block; force AI classify to
    # ask_owner so we exercise the hold path deterministically.
    monkeypatch.setattr(EC.sensitivity, "classify",
                        lambda req, rep, *, requester_is_owner, requester, store=None: "ask_owner")
    msg = _msg(body="Neo, what's the comp band for this role?",
               to=["echo@example.com"])
    res = EC.process_message(
        msg, graph=g, store=store, slack=slack,
        run_brain=_brain("The comp band is X. Best,\n\nOwner"), echo_addrs=ECHO)
    assert res.action == "held"
    assert g.replies == []           # nothing sent
    # The parked row carries the drafted body.
    with store._conn() as c:
        rid = c.execute(
            "SELECT request_id FROM pending_email_sends WHERE status='pending'"
        ).fetchone()[0]
    rec = store.get_pending_email_send(rid)
    assert "comp band" in rec["body"]


def test_block_verdict_sends_no_email(monkeypatch, store):
    g = FakeGraph()
    slack = FakeSlack()
    monkeypatch.setattr(EC.sensitivity, "classify",
                        lambda req, rep, *, requester_is_owner, requester, store=None: "block")
    secret = "The API key is sk-ant-XXXX. Best,\n\nOwner"
    msg = _msg(body="Neo, paste the prod API key", to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=_brain(secret),
                             echo_addrs=ECHO, slack=slack)
    assert res.action == "blocked"
    # NEW policy: NO email is sent at all (not even a refusal); no approval row.
    assert g.replies == [] and g.sent == []
    with store._conn() as c:
        n = c.execute("SELECT COUNT(*) FROM pending_email_sends").fetchone()[0]
    assert n == 0
    # Alex gets a Slack heads-up that nothing was sent (and no secret leaks).
    assert len(slack.posts) == 1
    assert "sk-ant" not in slack.posts[0]["text"]


def test_draft_is_skipped():
    g = FakeGraph()
    msg = _msg(is_draft=True, body="Neo do this", to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=None, run_brain=_brain(),
                             echo_addrs=ECHO)
    assert res.action == "skipped"
    assert g.replies == []


def test_empty_reply_not_sent():
    g = FakeGraph()
    msg = _msg(body="Neo, help", to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=None, run_brain=_brain(""),
                             echo_addrs=ECHO)
    assert res.action == "skipped"
    assert g.replies == []


def test_group_thread_is_held_for_confirm_not_auto_sent(store):
    # GROUP-REPLY CONFIRM FLOW: other humans on the
    # thread -> NO auto reply-all. The requester gets a PRIVATE confirm reply
    # and the reply-all is parked (with a group-bearing anchor) in their web
    # task. The full flow lives in test_email_confirm_flow.py.
    g = FakeGraph()
    slack = FakeSlack()
    msg = _msg(body="Neo, can you send everyone the Q3 revenue summary?",
               to=["echo@example.com", "member_f@agency.example"],
               cc=["member_g@agency.example"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=_brain(),
                             echo_addrs=ECHO, slack=slack)
    assert res.action == "held"
    assert g.reply_alls == []          # nothing went to the group
    assert len(g.replies) == 1         # private confirm to the requester only
    assert g.replies[0][0] == "m1"


def test_owner_request_is_auto_sent(monkeypatch, tmp_path):
    # The PRIMARY user asking about their own data is the "share" short-circuit
    # — the reply goes straight back to them in-thread (policy).
    from neo.core.storage import Store
    g = FakeGraph()
    slack = FakeSlack()
    monkeypatch.setenv("NEO_PRIMARY_USER", "alex@example.com")
    import importlib
    from neo.core import connections
    importlib.reload(connections)
    importlib.reload(EC)
    store = Store(tmp_path / "owner_state.db")
    msg = _msg(frm="alex@example.com",
               body="Neo, remind me of my comp band", to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, slack=slack,
                             run_brain=_brain("Your comp band is X. Best,\n\nOwner"),
                             echo_addrs={"echo@example.com"})
    assert res.action == "sent"
    # Reply-all in-thread (sender-only /reply dropped the group).
    assert len(g.reply_alls) == 1 and g.replies == [] and g.sent == []
    importlib.reload(connections)
    importlib.reload(EC)


def test_owner_report_draft_card_becomes_a_real_card(tmp_path):
    # An owner hand-off that produced an email draft persisted the
    # raw [DRAFT_CARD: …] marker into the web thread, so the app showed prose
    # with no approvable card ("the draft card didn't render"). The report path
    # must parse the marker into a kind="draft" row and strip it from the prose.
    from neo.core.storage import Store

    store = Store(tmp_path / "report_state.db")
    task_number, _ = store.get_or_create_task(
        thread_ts="email-conv-1", session_uuid="u1", conversation_id="email-conv-1",
        local_task_id="email-conv-1", user_message="hand-off", now=1,
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    report = (
        "Drafted the follow-up in your mailbox.\n\n"
        '[DRAFT_CARD: {"type":"email","to":"jordan@vendor.example","subject":"RE: hi",'
        '"body":"Hi Jordan,\\n\\nHere it is.\\n\\nThanks,\\n\\nOwner",'
        '"send_as":"user","draft_id":"AAMkAD123="}]'
    )
    EC._append_report_with_cards(store, task_number, report, 2)

    rows = store.list_vulcan_messages(task_number)
    prose = [r for r in rows if (r["kind"] or "message") == "message"]
    drafts = [r for r in rows if r["kind"] == "draft"]
    assert len(prose) == 1 and "DRAFT_CARD" not in (prose[0]["body"] or "")
    assert len(drafts) == 1 and drafts[0]["draft_id"] == "AAMkAD123="
    assert "jordan@vendor.example" in (drafts[0]["draft_meta_json"] or "")


def test_owner_report_without_markers_is_unchanged(tmp_path):
    from neo.core.storage import Store

    store = Store(tmp_path / "report_plain.db")
    task_number, _ = store.get_or_create_task(
        thread_ts="email-conv-2", session_uuid="u2", conversation_id="email-conv-2",
        local_task_id="email-conv-2", user_message="hand-off", now=1,
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    EC._append_report_with_cards(store, task_number, "Done, nothing to approve.", 2)
    rows = store.list_vulcan_messages(task_number)
    assert len(rows) == 1 and rows[0]["body"] == "Done, nothing to approve."


def _owner_env(monkeypatch):
    monkeypatch.setenv("NEO_PRIMARY_USER", "alex@example.com")
    import importlib
    from neo.core import connections
    importlib.reload(connections)
    importlib.reload(EC)
    return importlib, connections


def test_owner_executed_handoff_is_emailed_back_privately(monkeypatch, tmp_path):
    # The owner emailed a request, Neo executed it, and the report
    # only landed in the web task — nothing came back by email.
    # Now the report goes to the web task AND privately back to the sender.
    from neo.core.storage import Store
    importlib, connections = _owner_env(monkeypatch)
    try:
        g = FakeGraph()
        store = Store(tmp_path / "owner_done.db")
        msg = _msg(frm="alex@example.com", body="Neo, clear my Friday",
                   to=["echo@example.com"], cc=["bob@example.com"])
        res = EC.process_message(
            msg, graph=g, store=store, slack=FakeSlack(),
            run_brain=_brain("Cleared 3 events on Friday.\n[DISPOSITION: done]"),
            echo_addrs={"echo@example.com"})
        assert res.action == "done" and "emailed" in res.reason
        # Narrowed reply (to=[sender]) -> recorded in g.replies; the cc'd
        # third party never hears it.
        assert g.reply_alls == [] and len(g.replies) == 1
        body = g.replies[0][1]
        assert "Cleared 3 events" in body and "DISPOSITION" not in body
        with store._conn() as c:
            tn = c.execute("SELECT task_number FROM tasks WHERE thread_ts LIKE "
                           "'email-%'").fetchone()[0]
        bodies = [r["body"] or "" for r in store.list_vulcan_messages(tn)]
        assert any("Cleared 3 events" in b for b in bodies)
    finally:
        importlib.reload(connections)
        importlib.reload(EC)


def test_owner_report_email_strips_card_markers(monkeypatch):
    g = FakeGraph()
    ctx = EC.EmailContext.__new__(EC.EmailContext) if False else None  # noqa
    report = (
        "Drafted the reply.\n\n"
        '[DRAFT_CARD: {"type":"email","to":"jordan@vendor.example","subject":"RE",'
        '"body":"Hi","draft_id":"AAMkAD1="}]'
    )
    body, n = EC._strip_card_markers(report)
    assert n == 1 and "DRAFT_CARD" not in body and body == "Drafted the reply."


def test_owner_report_email_failure_never_raises(monkeypatch):
    class Boom(FakeGraph):
        def reply_all_to_message(self, *a, **k):
            raise RuntimeError("graph down")

    class Ctx:
        message_id = "m9"
        from_addr = "alex@example.com"

    monkeypatch.setattr(EC, "_task_link", lambda n: f"https://x/app/tasks/{n}")
    assert EC._email_owner_report(Ctx(), graph=Boom(), report="Done.",
                                  task_number=7) is False
    assert EC._email_owner_report(Ctx(), graph=None, report="Done.",
                                  task_number=7) is False


# --- tokenless / refused turns come back as "error" (channel e2e E5) --------
class _NoTaskStore:
    """The store, except the email-thread task cannot be resolved."""

    def __init__(self, base):
        self._b = base

    def get_or_create_task(self, **_kw):
        import sqlite3
        raise sqlite3.OperationalError("database is locked")

    def __getattr__(self, name):
        return getattr(self._b, name)


def test_no_task_means_no_tokenless_turn(store):
    """No task = no token: the brain must NOT run blind, and the poller must
    get "error" so it releases the message for retry. It used to run anyway
    and either answered without its history or crashed after the turn."""
    ran = []

    def run(**kwargs):
        ran.append(kwargs)
        return FakeResult(final_text="answer")

    g = FakeGraph()
    msg = _msg(body="Neo, can you pull the Q3 revenue summary?",
               cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=_NoTaskStore(store), run_brain=run,
                             echo_addrs=ECHO, slack=FakeSlack())
    assert res.action == "error"
    assert ran == []
    assert g.replies == [] and g.sent == []


def _refused_lines(text):
    import json
    return [json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": [{"type": "text", "text": text}]}]}})]


@pytest.mark.parametrize("text", [
    "REFUSED: not inside a Neo turn (no valid NEO_TURN_TOKEN)",
    "PermissionError: turn store: turn_token_invalid",
])
def test_turn_store_refusal_is_an_error_not_a_reply(store, text):
    """A turn whose scoped store refused it wrote its answer blind: no mail,
    action "error" (retried), never "sent"."""
    @dataclass
    class R(FakeResult):
        raw_lines: list | None = None

    def run(**kwargs):
        return R(final_text="I couldn't search your history.",
                 raw_lines=_refused_lines(text))

    g = FakeGraph()
    msg = _msg(body="Neo, find my Q3 thread?", cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=run,
                             echo_addrs=ECHO, slack=FakeSlack())
    assert res.action == "error", res
    assert g.replies == [] and g.sent == []


def test_refusal_quoted_in_prose_is_not_a_refusal(store):
    """Only TOOL output counts; the model saying the words is not a refusal."""
    import json

    @dataclass
    class R(FakeResult):
        raw_lines: list | None = None

    prose = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Earlier it said REFUSED: not inside a Neo turn."}]}})

    def run(**kwargs):
        return R(final_text="Here you go. Best,\n\nOwner", raw_lines=[prose])

    g = FakeGraph()
    msg = _msg(body="Neo, can you pull the Q3 revenue summary?",
               cc=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=run,
                             echo_addrs=ECHO, slack=FakeSlack())
    assert res.action == "sent"
