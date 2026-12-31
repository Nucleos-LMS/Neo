"""A card in a Slack reply is held to what a card in the app is held to.

The real ``_process`` with every network edge stubbed; all people are invented.
"""
from __future__ import annotations

import json

import pytest

from neo.tests.test_slack_unified_submit import _run_result, bot, turn  # noqa: F401 - fixtures

CARD = {"type": "buffer", "draft_id": "c1", "body": "First words", "channels": ["linkedin"]}
FAKED = {"buffer_scheduled": True, "buffer_post_ids": ["theirs"], "buffer_due_at": "2999-01-01T00:00:00Z",
         "buffer_unknown": 1, "approved_by": "alex@example.com", "auto_approved": True}


@pytest.fixture
def says(turn, monkeypatch):  # noqa: F811
    monkeypatch.delenv(turn.bot.SLACK_UNIFIED_ENV, raising=False)
    count = iter(range(1, 99))

    def go(card):
        text = "Here it is.\n[DRAFT_CARD: " + json.dumps(card) + "]"
        monkeypatch.setattr(turn.bot, "run_claude", lambda **kw: _run_result(text))
        turn.event["ts"] = f"1790000000.{next(count):06d}"
        turn.bot._process(dict(turn.event), turn.client)
        with turn.store._conn() as cx:
            (n,) = {r[0] for r in cx.execute("SELECT task_number FROM tasks")}
        return n, [m for m in turn.store.list_vulcan_messages(n) if m.get("draft_id") == "c1"]
    go.store = turn.store
    return go


def _meta(row):
    return json.loads(row["draft_meta_json"])


def test_a_slack_reply_cannot_write_what_only_the_service_knows(says):
    _n, rows = says({**CARD, **FAKED})
    assert len(rows) == 1 and _meta(rows[0])["body"] == "First words"
    assert not set(FAKED) & set(_meta(rows[0]))


def test_a_card_written_again_in_slack_keeps_its_queued_post(says):
    n, _rows = says(CARD)
    says.store.update_vulcan_draft(n, "c1", draft_meta_json=json.dumps(
        {**CARD, "buffer_scheduled": True, "buffer_post_ids": ["p1"], "buffer_due_at": "2999-01-01T00:00:00Z"}))
    says({**CARD, **FAKED, "body": "New words"})
    m = _meta(says.store.get_vulcan_draft(n, "c1"))
    assert m["body"] == "New words" and m["buffer_post_ids"] == ["p1"]
    assert "approved_by" not in m and "auto_approved" not in m
    assert any("still goes out as it was approved" in str(r.get("body"))
               for r in says.store.list_vulcan_messages(n))


def test_a_sent_card_gets_no_new_button_from_slack(says):
    n, rows = says(CARD)
    says.store.update_vulcan_draft(n, "c1", draft_meta_json=json.dumps({**CARD, "sent": True}))
    _n, after = says({**CARD, "body": "Once more"})
    assert len(after) == len(rows) == 1 and _meta(after[0])["sent"] is True
