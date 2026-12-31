"""One email, one card — even when a revision re-creates the provider draft.

The bug: a thread showed two emails as sent when only
one ever went out. Three revisions of one reply had produced three
Outlook drafts, so the thread carried two cards whose draft ids differed — the
per-draft_id dedupe cannot pair those — and when the live one was sent the
stale one flipped to Sent too: its provider draft 404s, and the Sent-Items
probe matched the real send because a revision's body is a near-copy of what
went out.

Three guards, tested here:

  1. a new card for an email the thread already has retires the old card
     (``superseded_by`` on the old row, ``supersedes`` on the new one), so the
     duplicate never renders;
  2. a retired card may not claim a send in the Sent-Items scan;
  3. the send path records WHICH message it produced, so
     ``claimed_sent_message_ids`` — the existing "one send, one card" rule —
     finally has an id to work with.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes import tasks as t  # noqa: E402

_API = Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "api.py"


def _card(**kw):
    base = {"type": "email", "subject": "RE: Q2 project data",
            "to": ["skyler.example@example.org"], "cc": ["neo@example.com"],
            "body": "Hi Riley,", "draft_id": "AAMk-new"}
    base.update(kw)
    return base


# --- is this the same email under a new draft id? -----------------------------

def test_same_conversation_is_the_same_email():
    prev = _card(draft_id="AAMk-old", conversation_key="conv-1")
    new = _card(conversation_key="conv-1")
    assert t._same_email_under_a_new_draft(prev, new)


def test_a_different_conversation_is_a_different_email():
    prev = _card(draft_id="AAMk-old", conversation_key="conv-1")
    new = _card(conversation_key="conv-2")
    assert not t._same_email_under_a_new_draft(prev, new)


def test_subject_and_recipients_match_when_no_conversation_is_known():
    assert t._same_email_under_a_new_draft(_card(draft_id="AAMk-old"), _card())
    # Re:/Fwd: churn on a thread is not a different email.
    assert t._same_email_under_a_new_draft(
        _card(draft_id="AAMk-old", subject="Q2 project data"), _card())


def test_a_different_recipient_is_a_different_email():
    """Cards to two different people can coexist on one task. Retiring one
    for the other would delete a draft that still has to be sent."""
    prev = _card(draft_id="AAMk-old", to=["rowan.example@example.org"])
    assert not t._same_email_under_a_new_draft(prev, _card())


def test_a_different_subject_is_a_different_email():
    prev = _card(draft_id="AAMk-old", subject="Q3 forecast")
    assert not t._same_email_under_a_new_draft(prev, _card())


def test_non_email_cards_are_never_paired():
    prev = _card(draft_id="slack-1", type="slack")
    assert not t._same_email_under_a_new_draft(prev, _card())


# --- retiring the stale card --------------------------------------------------

def _store(tmp_path, name="s.db"):
    import importlib
    from neo.core import storage
    importlib.reload(storage)
    return storage.Store(tmp_path / name)


def _add(st, draft_id, meta, task=1, now=1789000000):
    st.append_vulcan_message(
        task_number=task, author="echo", source="vulcan", body="",
        now=now, kind="draft", draft_id=draft_id,
        draft_meta_json=json.dumps(meta),
    )


def _meta(st, draft_id, task=1):
    return json.loads(st.get_vulcan_draft(task, draft_id)["draft_meta_json"])


def test_the_new_card_retires_the_old_one(tmp_path):
    st = _store(tmp_path)
    _add(st, "AAMk-old", _card(draft_id="AAMk-old"))
    new = _card()
    assert t._supersede_prior_email_cards(st, 1, new) == ["AAMk-old"]
    assert new["supersedes"] == ["AAMk-old"]
    old = _meta(st, "AAMk-old")
    assert old["superseded_by"] == "AAMk-new"
    assert old["superseded_at"]


def test_a_sent_card_is_history_and_is_never_retired(tmp_path):
    """The whole point is that what actually went out keeps its card."""
    st = _store(tmp_path, "s2.db")
    _add(st, "AAMk-old", _card(draft_id="AAMk-old", sent=True, sent_at=1789000001))
    new = _card()
    assert t._supersede_prior_email_cards(st, 1, new) == []
    assert "supersedes" not in new
    assert "superseded_by" not in _meta(st, "AAMk-old")


def test_an_unrelated_pending_card_survives(tmp_path):
    st = _store(tmp_path, "s3.db")
    _add(st, "AAMk-other", _card(draft_id="AAMk-other",
                                 to=["rowan.example@example.org"],
                                 subject="Quarterly summary"))
    assert t._supersede_prior_email_cards(st, 1, _card()) == []
    assert "superseded_by" not in _meta(st, "AAMk-other")


def test_retiring_is_idempotent_across_revisions(tmp_path):
    """Three revisions leave one live card, not a chain of half-retired ones."""
    st = _store(tmp_path, "s4.db")
    _add(st, "AAMk-v1", _card(draft_id="AAMk-v1"))
    v2 = _card(draft_id="AAMk-v2")
    t._supersede_prior_email_cards(st, 1, v2)
    _add(st, "AAMk-v2", v2)
    v3 = _card(draft_id="AAMk-v3")
    assert t._supersede_prior_email_cards(st, 1, v3) == ["AAMk-v2"]
    assert _meta(st, "AAMk-v1")["superseded_by"] == "AAMk-v2"
    assert _meta(st, "AAMk-v2")["superseded_by"] == "AAMk-v3"


def test_cards_on_another_task_are_untouched(tmp_path):
    st = _store(tmp_path, "s5.db")
    _add(st, "AAMk-old", _card(draft_id="AAMk-old"), task=2)
    assert t._supersede_prior_email_cards(st, 1, _card()) == []


# --- a retired card may not claim a send --------------------------------------

def test_the_sent_items_scan_skips_a_superseded_card():
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    guard = src[:src.index('for s in g.list_mail(folder="sentitems"')]
    guard = guard[guard.rindex("if want and fp"):]
    assert 'not meta.get("superseded_by")' in guard, (
        "a card replaced by a revision must not match the real send"
    )
    assert "claimed" in scan


# --- the send records which message it produced -------------------------------

def test_send_stamps_the_sent_message_id():
    src = (Path(__file__).resolve().parents[3]
           / "neo" / "web" / "routes" / "tasks.py").read_text()
    block = src[src.index("def _send_task_draft("):]
    assert "_resolve_sent_message_id(meta, _pre_internet_id)" in block
    assert '_pre_internet_id = (_msg or {}).get("internetMessageId")' in block


def test_resolve_sent_message_id_prefers_the_consumed_draft(monkeypatch):
    class _G:
        def get_mail(self, mid):
            assert mid == "AAMk-live"
            return {"id": "AAMk-sent", "isDraft": False}

    monkeypatch.setattr(t, "_graph_for_sent_lookup", lambda: _G())
    assert t._resolve_sent_message_id(
        {"draft_id": "AAMk-live"}, "<imid@x>") == "AAMk-sent"


def test_resolve_sent_message_id_falls_back_to_internet_message_id(monkeypatch):
    """Moving to Sent mints a new id; the internetMessageId carries over."""
    class _G:
        def get_mail(self, mid):
            raise RuntimeError("404 not found")

        def _graph_call(self, method, path, **kw):
            assert "sentitems" in path and "internetMessageId" in path
            return {"value": [{"id": "AAMk-in-sent"}]}

    monkeypatch.setattr(t, "_graph_for_sent_lookup", lambda: _G())
    assert t._resolve_sent_message_id(
        {"draft_id": "AAMk-gone"}, "<imid@x>") == "AAMk-in-sent"


def test_resolve_sent_message_id_skips_cards_with_no_provider_draft(monkeypatch):
    def _boom():
        raise AssertionError("must not touch Graph for a synthetic card")

    monkeypatch.setattr(t, "_graph_for_sent_lookup", _boom)
    assert t._resolve_sent_message_id({"draft_id": "emailreply-12"}, None) is None
    assert t._resolve_sent_message_id(
        {"draft_id": "r123", "send_via": "google_altpersonal"}, None) is None
