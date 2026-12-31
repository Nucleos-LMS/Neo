"""A card PATCH that echoes the card's own stored body must not clobber a
newer provider-side edit.

An agent turn edited the Outlook draft directly via GraphClient.update_draft
and never re-emitted the card, so the stored card meta kept the OLD body.
Opening the card PATCHed that old body back. Outlook reverted twice
(00:22Z, 00:48Z). An unchanged body is not an edit. A changed one still is.

No real mail: the Graph client is a fake holding the draft body.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

DID = "AAMkReal4042AACcjHxSAAA="
BODY_A = "Hi Casey,\n\nOld text the card still holds."
BODY_B = "Hi Casey,\n\nNewer text an agent turn wrote straight to Outlook."
BODY_C = "Hi Casey,\n\nA real edit typed on the card."


class _Store:
    def __init__(self, meta):
        self.row = {"draft_meta_json": json.dumps(meta), "draft_id": meta.get("draft_id")}
        self.updated = None

    def get_vulcan_draft(self, tn, did):
        return self.row

    def update_vulcan_draft(self, tn, did, *, draft_meta_json, body=None, now=None):
        self.updated = json.loads(draft_meta_json)
        self.row = {**self.row, "draft_meta_json": draft_meta_json}


class _Outlook:
    """The provider draft. update_draft records every PATCH and applies it."""

    def __init__(self, body):
        self.body = body
        self.calls = []

    def update_draft(self, draft_id, **kw):
        self.calls.append(dict(kw))
        if "body" in kw:
            self.body = kw["body"]


@pytest.fixture
def env(monkeypatch):
    from neo.web.routes import tasks as T
    outlook = _Outlook(BODY_B)  # the agent already edited it provider-side
    # No bot.update_draft seam: exercise the real Graph leg of the push.
    monkeypatch.setattr(T, "_send_module", lambda: types.SimpleNamespace())
    monkeypatch.setattr(T, "_owner_graph_clients", lambda task: [outlook])
    store = _Store({"type": "email", "draft_id": DID, "to": ["casey@example.com"],
                    "subject": "Re: vendors", "body": BODY_A})
    return T, store, outlook


def _patch(T, store, fields):
    return T._update_task_draft(store=store, task={"task_number": 4042},
                                draft_id=DID, fields=fields)


@pytest.mark.parametrize("echo", [BODY_A, BODY_A + "\n", "  " + BODY_A.replace("\n\n", "\n")])
def test_unchanged_body_echo_never_reaches_provider(env, echo):
    T, store, outlook = env
    out = _patch(T, store, {"body": echo})
    assert out.get("ok"), out
    assert not any("body" in c for c in outlook.calls), outlook.calls
    assert outlook.body == BODY_B          # the newer provider-side edit survives


def test_echo_alongside_real_cc_change_pushes_only_the_cc(env):
    T, store, outlook = env
    out = _patch(T, store, {"body": BODY_A, "cc": ["shiloh@example.com"]})
    assert out.get("ok"), out
    assert outlook.calls == [{"cc": ["shiloh@example.com"]}]
    assert outlook.body == BODY_B


def test_changed_body_is_still_pushed(env):
    T, store, outlook = env
    out = _patch(T, store, {"body": BODY_C})
    assert out.get("ok"), out
    assert outlook.calls and outlook.calls[-1]["body"] == BODY_C
    assert outlook.body == BODY_C
    assert store.updated["body"] == BODY_C
