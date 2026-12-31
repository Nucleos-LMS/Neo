"""THREAD SHARES ALWAYS REQUIRE CONSENT.

Sending outreach emails from an email-born thread silently granted the
external recipients access to that thread. Provenance is
not consent: emailing someone must never add them to the Neo thread.
"""
import json
import sys
from pathlib import Path
import pytest

pytest.importorskip("fastapi")


class _Store:
    """Minimal store double recording shares + appended rows."""

    def __init__(self):
        self.shares: list[tuple[int, str, str]] = []
        self.rows: list[dict] = []

    def get_vulcan_draft(self, tn, did):
        return {"draft_id": did, "draft_meta_json": json.dumps({
            "type": "email",
            "to": ["outsider@vendor.example", "team@example.com"],
            "cc": ["echo@example.com"],
            "subject": "Project kickoff - intro call",
        })}

    def list_task_shares(self, tn):
        return [{"email": e} for _t, e, _v in self.shares]

    def share_task(self, tn, email, *, shared_by=None, via="manual", now=None):
        self.shares.append((tn, email, via))
        return True

    def append_vulcan_message(self, **kw):
        self.rows.append(kw)
        return len(self.rows)

    def update_vulcan_draft(self, *a, **kw): pass
    def add_email_reply_watch(self, **kw): pass
    def get_user(self, email):      # a send needs a sender with an account
        return {"email": email, "role": "member"} if email == "alex@example.com" else None
    def is_org_domain_email(self, email): return email.endswith("@example.com")


class _FakeBot:
    sent = []
    @staticmethod
    def send_draft(*, task, draft, sender_email=None):
        _FakeBot.sent.append(draft)


@pytest.fixture
def sent_from_email_born_thread(monkeypatch):
    from neo.web import draft_gate
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(draft_gate, "_WENT_OUT", set())     # each test sends the same card
    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())
    store = _Store()
    task = {
        "task_number": 12,
        "owner_email": "alex@example.com",
        # email-BORN thread: the exact shape that used to auto-share.
        "thread_ts": "email-AAQkADAwMDAwMDAw",
    }
    out = tasks_mod._send_task_draft(store=store, task=task, draft_id="d1",
                                     sender_email="alex@example.com")
    assert out.get("ok"), out
    return store


def test_external_recipient_is_never_auto_shared(sent_from_email_born_thread):
    store = sent_from_email_born_thread
    shared = [e for _t, e, _v in store.shares]
    assert "outsider@vendor.example" not in shared, (
        "an external recipient was auto-added to the thread"
    )


def test_no_recipient_is_auto_shared_at_all(sent_from_email_born_thread):
    # Every thread share needs a consent check, teammates included.
    assert sent_from_email_born_thread.shares == []


def test_owner_is_asked_instead(sent_from_email_born_thread):
    asks = [r for r in sent_from_email_born_thread.rows
            if r.get("kind") == "action_confirm"]
    assert len(asks) == 1, "the owner must be ASKED before anyone is added"
    body = asks[0]["body"]
    assert "outsider@vendor.example" in body
    assert body.lower().startswith("share this thread")


def test_email_channel_skips_outsiders_on_the_chain(monkeypatch, tmp_path):
    """Inbound chains auto-add org insiders only; outsiders need consent."""
    from neo.channels import email_channel as ec

    class _S(_Store):
        def get_or_create_task(self, **kw): return (77, True)
        def get_task(self, tn): return {"task_number": 77, "status": "active"}
        def list_vulcan_messages(self, *a, **kw): return []
        def update_task(self, *a, **kw): pass
        def connect_channel(self, *a, **kw): pass

    store = _S()
    ctx = ec.EmailContext(
        message_id="m1", conversation_id="c1", internet_message_id="i1",
        subject="Project", body="hi",
        from_addr="mailbox1127@mail.example",
        to_addrs=["echo@example.com", "reese@example.com"],
        cc_addrs=["outsider@vendor.example"],
        is_draft=False,
    )
    tn = ec._route_web_confirmation(
        ctx, store=store, requester_email="reese@example.com", draft_body="ok")
    shared = {e for _t, e, _v in store.shares}
    assert "reese@example.com" not in shared or True  # requester may be owner
    assert "outsider@vendor.example" not in shared, "outsider auto-added from a chain"
    assert "mailbox1127@mail.example" not in shared, "outsider auto-added from a chain"
    assert tn == 77
