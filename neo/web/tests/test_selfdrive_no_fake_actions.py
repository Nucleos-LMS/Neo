"""Self-drive must never fabricate a human action.

Hands-free self-driving can compose a turn asserting, in the owner's first
person, an action no human took ("I just tapped Approve & ship"). The
autonomous SEND is gone; what this suite pins is the remaining hole: the
suggestion card's BODY becomes the owner's own message the moment they tap
it, so a fabricated claim inside the draft is still one tap from publishing.

The contract under test:
 1. scrub_selfdrive_claims rewrites every first-person physical/approval
    action claim into a request ("Please tap Approve & ship") and names the
    verbs it hit.
 2. Benign phrasing — a request, second person, a suggestion, a conditional —
    passes through byte-identical.
 3. The poller parks the REWRITTEN body and logs turn_audit event
    ``selfdrive_claim_blocked`` with the task and owner; a clean compose
    parks untouched and logs nothing.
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

from neo.web.routes import tasks as tasks_mod  # noqa: E402
from neo.web.selfdrive_guard import AUDIT_EVENT, scrub_selfdrive_claims  # noqa: E402


# -- the matcher, on its own ------------------------------------------------

@pytest.mark.parametrize("claim,expect_text,expect_verbs", [
    ("I just tapped Approve & ship on the Acme Store order.",
     "Please tap Approve & ship on the Acme Store order.", ["tap"]),
    ("I've approved the invoice.", "Please approve the invoice.", ["approve"]),
    # The curly apostrophe is what the model actually emits.
    ("I’ve already confirmed the slot.", "Please confirm the slot.", ["confirm"]),
    ("I have signed the SOW.", "Please sign the SOW.", ["sign"]),
    ("I went ahead and paid the deposit.", "Please pay the deposit.", ["pay"]),
    ("I'm sending it now.", "Please send it now.", ["send"]),
    ("I am approving this as we speak.", "Please approve this as we speak.",
     ["approve"]),
    ("I hit send on the reply.", "Please send on the reply.", ["send"]),
    ("I clicked the checkout button.", "Please click the checkout button.",
     ["click"]),
])
def test_fabricated_claims_are_rewritten_to_requests(claim, expect_text, expect_verbs):
    out, hits = scrub_selfdrive_claims(claim)
    assert out == expect_text
    assert hits == expect_verbs


def test_every_claim_in_a_body_is_rewritten_not_just_the_first():
    body = ("I tapped Approve & ship this morning. Separately, "
            "I sent the follow-up to Drew.")
    out, hits = scrub_selfdrive_claims(body)
    assert out == ("Please tap Approve & ship this morning. Separately, "
                   "Please send the follow-up to Drew.")
    assert sorted(hits) == ["send", "tap"]


@pytest.mark.parametrize("benign", [
    "Please tap Approve & ship if this looks right.",
    "You approved this yesterday, so the next step is the invoice.",
    "I suggest sending the Acme Store quote.",
    "I can send it once you approve.",
    "I'll draft the reply and park it for your tap.",
    "Alex approved the budget on the call.",   # third person
    "The card was sent to the thread.",        # passive, no actor claim
    "",
])
def test_benign_phrasing_passes_through_untouched(benign):
    out, hits = scrub_selfdrive_claims(benign)
    assert out == benign
    assert hits == []


# -- the poller wires it in -------------------------------------------------
# Harness mirrors neo/web/tests/test_self_driving.py: pinned composer, no live
# worker, Neo holding the last word so a draft is due.

@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def _task(store, *, body: str = "do the thing") -> int:
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message=body, now=int(time.time()),
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    return n


def _say(store, n, who, body):
    return store.append_vulcan_message(
        task_number=n, author=who, source="vulcan", kind="message", body=body,
        now=int(time.time()),
    )


class _App:
    def __init__(self, store):
        self.state = types.SimpleNamespace(store=store)


@pytest.fixture
def idle(monkeypatch):
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda n: [])


@pytest.fixture
def model_says(monkeypatch):
    box = {"text": "Go with the Acme Store quote."}

    def _compose(task, rows, **kw):
        return box["text"]

    monkeypatch.setattr(tasks_mod, "_self_drive_compose", _compose)
    return box


def _drafts(store, n):
    return [
        m for m in store.list_vulcan_messages(n, since_id=0)
        if (m.get("kind") or "") == "draft"
        and str(m.get("draft_id") or "").startswith(tasks_mod.SELF_DRIVE_PREFIX)
    ]


def _armed_thread(store):
    n = _task(store)
    _say(store, n, "alex@example.com", "which one?")
    _say(store, n, "echo", "Acme Store has the sample item at $100. Want it?")
    store.set_self_driving(n, enabled=True)
    return n


def test_a_fabricated_claim_parks_rewritten_and_is_audited(store, idle, model_says):
    n = _armed_thread(store)
    model_says["text"] = "I just tapped Approve & ship on the Acme Store order."

    assert tasks_mod.poll_self_driving(_App(store)) == 1

    rows = _drafts(store, n)
    assert len(rows) == 1
    meta = json.loads(rows[0]["draft_meta_json"])
    body = meta["body"]
    assert "I just tapped" not in body
    assert body == "Please tap Approve & ship on the Acme Store order."

    audit = store.list_turn_audit(event=AUDIT_EVENT)
    assert len(audit) == 1
    row = audit[0]
    assert row["task_number"] == n
    assert row["requester"] == "alex@example.com"
    assert "tap" in row["detail"]


def test_a_benign_suggestion_parks_byte_identical_with_no_audit_row(store, idle, model_says):
    n = _armed_thread(store)
    model_says["text"] = "Please tap Approve & ship if the Acme Store quote looks right."

    assert tasks_mod.poll_self_driving(_App(store)) == 1

    meta = json.loads(_drafts(store, n)[0]["draft_meta_json"])
    assert meta["body"] == "Please tap Approve & ship if the Acme Store quote looks right."
    assert store.list_turn_audit(event=AUDIT_EVENT) == []
