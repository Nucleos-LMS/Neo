"""A credential-failure send must offer a Connect card, not a dead end
(Alex: a staging test refused correctly but text-only)."""
import json
import sys
from pathlib import Path


import pytest


def test_draft_send_error_carries_connect_slug():
    from neo.domain import draft_send
    e = draft_send.DraftSendError("no token", connect_slug="slack")
    assert e.connect_slug == "slack"
    assert draft_send.DraftSendError("plain").connect_slug is None


def test_send_as_user_without_token_offers_slack_connect(monkeypatch):
    from neo.domain import draft_send
    from neo.channels.slack import slack_api
    monkeypatch.setenv("VULCAN_ENV", "prod")  # env_guard: mocked transmit
    monkeypatch.setattr(slack_api, "can_send_as_user", lambda requester=None: False)
    with pytest.raises(draft_send.DraftSendError) as exc:
        draft_send._send_slack({
            "type": "slack", "to": "Harper", "body": "hi",
            "send_as": "user", "_sender_email": "alex@example.com",
        })
    assert exc.value.connect_slug == "slack"


def test_send_failure_appends_connect_card(monkeypatch, tmp_path):
    from neo.web.routes import tasks as tasks_mod

    appended = []

    class _Store:
        def get_user(self, email):
            return {"email": email, "role": "owner"}
        def get_vulcan_draft(self, tn, did):
            return {"draft_id": did,
                    "draft_meta_json": json.dumps({"type": "slack", "to": "Harper",
                                                   "send_as": "user"})}
        def get_user(self, email):
            return {"email": email, "role": "member"}
        def list_vulcan_messages(self, tn, since_id=0):
            return []
        def append_vulcan_message(self, **kw):
            appended.append(kw)
            return 1

    class _FakeBot:
        @staticmethod
        def send_draft(*, task, draft, sender_email=None):
            from neo.domain import draft_send
            raise draft_send.DraftSendError("no slack token", connect_slug="slack")

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())
    out = tasks_mod._send_task_draft(
        store=_Store(), task={"task_number": 7, "owner_email": "alex@example.com"},
        draft_id="d1", sender_email="alex@example.com",
    )
    assert out.get("error") == "send_failed"
    assert out.get("connect_slug") == "slack"
    cards = [a for a in appended if a.get("kind") == "connect"]
    assert len(cards) == 1
    meta = json.loads(cards[0]["draft_meta_json"])
    assert meta["slug"] == "slack"
    assert meta.get("start_route")  # one-tap OAuth start present
