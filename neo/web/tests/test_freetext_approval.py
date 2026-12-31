"""G1 — host-owned arming: the free-text approval resolver and its hook.

Two invariants:

1. ONLY A HOST-VERIFIED HUMAN ARMS A DISPATCH. ``_send_task_draft`` refuses
   a missing or machine identity outright — a machine identity
   ("selfdrive-auto") must never arm a send, and an
   unattributed send is exactly the shape a synthesized approval takes.
2. THE RESOLVER IS TOO NARROW TO ABUSE. It sees only the human's message and
   the pending cards' labels, and its only possible output is one of those
   cards' ids — a hallucinated id, a condition, ambiguity, or any failure
   selects NOTHING, and the message takes the ordinary full-model turn.
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from neo.core import approval_resolver as ar  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402


# --------------------------------------------------------------------------
# 1. The arming gate on the dispatch path itself
# --------------------------------------------------------------------------

@pytest.mark.parametrize("who", [None, "", "echo", "neo", "web", "selfdrive-auto",
                                 "system", "auto", "reminder", "email",
                                 "not-an-email"])
def test_a_machine_or_missing_identity_never_arms(who):
    assert tasks_mod._host_armed_identity(who) is None


def test_a_session_email_arms():
    assert tasks_mod._host_armed_identity(" Alex@Example.com ") == "alex@example.com"


def test_send_task_draft_refuses_an_unarmed_dispatch():
    out = tasks_mod._send_task_draft(
        store=object(), task={"task_number": 9}, draft_id="d1",
        sender_email=None)
    assert out["error"] == "not_armed" and out["status"] == 403


def test_send_task_draft_refuses_a_machine_author():
    out = tasks_mod._send_task_draft(
        store=object(), task={"task_number": 9}, draft_id="d1",
        sender_email="selfdrive-auto")
    assert out["error"] == "not_armed" and out["status"] == 403


# --------------------------------------------------------------------------
# 2. The resolver's containment
# --------------------------------------------------------------------------

def _card(did="email-1", dtype="email", **meta):
    m = {"type": dtype, "to": ["member_f@x.com"], "subject": "Quote", **meta}
    return {"kind": "draft", "draft_id": did, "draft_meta_json": json.dumps(m)}


def test_pending_cards_keeps_only_unsent_dispatchable_types():
    rows = [
        _card("email-1"),
        _card("sent-1", sent=True),
        _card("selfmod-1", dtype="selfmod"),
        _card("imsg-1", dtype="imessage"),        # no dispatch branch → out
        _card("cart-1", dtype="cart"),
        _card("slack-1", dtype="slack"),
    ]
    assert [c["draft_id"] for c in ar.pending_cards(rows)] == [
        "email-1", "slack-1"]


def test_a_reissued_card_supersedes_its_prior_row():
    rows = [_card("email-1", subject="v1"),
            _card("email-1", subject="v2")]
    cards = ar.pending_cards(rows)
    assert len(cards) == 1 and "v2" in cards[0]["label"]


def test_a_superseding_row_that_is_sent_removes_the_card():
    rows = [_card("email-1"), _card("email-1", sent=True)]
    assert ar.pending_cards(rows) == []


@pytest.mark.parametrize("body", ["yes, send it", "approved", "lgtm",
                                  "go ahead", "ship it", "👍", "good to go"])
def test_approvalish_text_passes_the_prefilter(body):
    assert ar.looks_approvalish(body) is True


@pytest.mark.parametrize("body", [
    "", None, "what's the weather in Boise?",
    "x" * 300,                           # long message is never a bare approval
])
def test_non_approval_text_is_filtered_before_any_model_call(body):
    calls = []
    assert ar.resolve(body, [{"draft_id": "d", "type": "email", "label": "e"}],
                      complete=lambda p: calls.append(p)) is None
    assert calls == [], "the prefilter must save the model round-trip"


def test_resolve_accepts_only_an_id_the_human_was_shown():
    cards = [{"draft_id": "email-1", "type": "email", "label": "email to member_f"}]
    picked = ar.resolve("yes send it", cards,
                        complete=lambda p: '{"draft_id": "email-1"}')
    assert picked == "email-1"


def test_a_hallucinated_id_selects_nothing():
    cards = [{"draft_id": "email-1", "type": "email", "label": "email to member_f"}]
    assert ar.resolve("yes send it", cards,
                      complete=lambda p: '{"draft_id": "email-99"}') is None


@pytest.mark.parametrize("raw", [None, "", "no json here",
                                 '{"draft_id": null}', "{broken",
                                 '{"draft_id": 42}'])
def test_every_failure_mode_selects_nothing(raw):
    cards = [{"draft_id": "email-1", "type": "email", "label": "email to member_f"}]
    assert ar.resolve("send it", cards, complete=lambda p: raw) is None


def test_a_raising_model_call_selects_nothing():
    cards = [{"draft_id": "email-1", "type": "email", "label": "email to member_f"}]
    def boom(p):
        raise RuntimeError("engine down")
    assert ar.resolve("send it", cards, complete=boom) is None


def test_the_prompt_carries_labels_never_bodies():
    seen = {}
    cards = [{"draft_id": "email-1", "type": "email",
              "label": "email to member_f@x.com — Quote"}]
    ar.resolve("send it", cards,
               complete=lambda p: seen.update(prompt=p) or '{"draft_id": null}')
    assert "email to member_f@x.com" in seen["prompt"]
    assert "send it" in seen["prompt"]


# --------------------------------------------------------------------------
# 3. The hook: host dispatches, model turn never runs
# --------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def _task(store):
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="draft it", now=int(time.time()),
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    return n


def _park_card(store, n, did="email-1"):
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id=did,
        draft_meta_json=json.dumps(
            {"type": "email", "to": ["member_f@x.com"], "subject": "Quote"}),
        now=int(time.time()))
    # The thread was open in front of them.
    tasks_mod.card_seen._put_card(("alex@example.com", n, did), store.get_vulcan_draft(n, did),
                                  store.get_task(n))


def test_an_unconditional_yes_dispatches_as_the_session_user(
        store, monkeypatch):
    n = _task(store)
    _park_card(store, n)
    sent = []
    monkeypatch.setattr(
        tasks_mod, "_send_task_draft",
        lambda **kw: sent.append(kw) or {"ok": True})
    monkeypatch.setattr(
        ar, "resolve", lambda body, cards, **kw: cards[0]["draft_id"])

    out = tasks_mod.try_freetext_approval(
        store=store, task=store.get_task(n), body="yes, send it",
        author="alex@example.com")
    assert out is not None and out["approval_resolved"] == "email-1"
    assert len(sent) == 1
    assert sent[0]["sender_email"] == "alex@example.com", (
        "the dispatch is attributed to the SESSION author, nobody else")
    # The human's message landed in the thread.
    bodies = [m["body"] for m in store.list_vulcan_messages(n, since_id=0)]
    assert "yes, send it" in bodies


def test_a_machine_author_never_reaches_the_resolver(store, monkeypatch):
    n = _task(store)
    _park_card(store, n)
    monkeypatch.setattr(ar, "resolve",
                        lambda *a, **k: pytest.fail("resolver must not run"))
    assert tasks_mod.try_freetext_approval(
        store=store, task=store.get_task(n), body="yes, send it",
        author="selfdrive-auto") is None


def test_no_pending_cards_means_no_resolution(store, monkeypatch):
    n = _task(store)
    monkeypatch.setattr(ar, "resolve",
                        lambda *a, **k: pytest.fail("no cards, no call"))
    assert tasks_mod.try_freetext_approval(
        store=store, task=store.get_task(n), body="yes, send it",
        author="alex@example.com") is None


def test_an_unresolved_message_falls_through_to_the_normal_turn(
        store, monkeypatch):
    n = _task(store)
    _park_card(store, n)
    monkeypatch.setattr(ar, "resolve", lambda *a, **k: None)
    assert tasks_mod.try_freetext_approval(
        store=store, task=store.get_task(n),
        body="send it but fix the date first",
        author="alex@example.com") is None
    # Nothing was appended — the composer path owns this message now.
    bodies = [m["body"] for m in store.list_vulcan_messages(n, since_id=0)]
    assert "send it but fix the date first" not in bodies


def test_a_failed_dispatch_is_reported_in_thread_not_retried(
        store, monkeypatch):
    n = _task(store)
    _park_card(store, n)
    monkeypatch.setattr(
        tasks_mod, "_send_task_draft",
        lambda **kw: {"error": "send_failed", "detail": "graph 502",
                      "status": 502})
    monkeypatch.setattr(
        ar, "resolve", lambda body, cards, **kw: cards[0]["draft_id"])
    out = tasks_mod.try_freetext_approval(
        store=store, task=store.get_task(n), body="send it",
        author="alex@example.com")
    assert out is not None
    bodies = [m["body"] for m in store.list_vulcan_messages(n, since_id=0)]
    assert any("send failed" in b and "graph 502" in b for b in bodies), (
        "the human approved and must be told the send did not happen")
