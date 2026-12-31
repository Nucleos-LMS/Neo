"""One reply card per email card.

Avery: tapping Reply all on a received-email card
appended a NEW detached draft card on every tap ("Every time you click it,
it's doing a new one"). The reply endpoint now hands back the open reply it
already made for that card, and a mode switch replaces it instead of
stacking a second one.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes import api  # noqa: E402
from neo.web.routes import tasks as t  # noqa: E402


class _Graph:
    def __init__(self):
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.bodies: dict[str, str] = {}

    def _graph_call(self, method, path):
        rid = f"AAMk-reply-{len(self.created) + 1}"
        self.created.append(path.rsplit("/", 1)[-1])
        return {"id": rid}

    def get_mail(self, rid):
        return {"id": rid, "subject": "RE: Case", "conversationId": "conv-1",
                "toRecipients": [{"emailAddress": {"address": "a@example.org"}}],
                "ccRecipients": [], "body": {"contentType": "text", "content": "> quoted"}}

    def update_draft(self, rid, body=""):
        self.bodies[rid] = body

    def delete_message(self, rid):
        self.deleted.append(rid)


class _Req:
    def __init__(self, mode):
        self._mode = mode

    async def json(self):
        return {"mode": self._mode}


def _setup(tmp_path, monkeypatch):
    import importlib
    from neo.core import storage
    importlib.reload(storage)
    st = storage.Store(tmp_path / "s.db")
    g = _Graph()
    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": "o@example.org"})
    monkeypatch.setattr(api, "_scoped_store", lambda r: st)
    monkeypatch.setattr(api, "_can_access", lambda task, r: True)
    monkeypatch.setattr(st, "get_task", lambda n: {"task_number": n, "owner_email": "o@example.org"})
    monkeypatch.setattr(t, "_owner_graph_clients", lambda task: [g])
    st.append_vulcan_message(
        task_number=1, author="echo", source="vulcan", body="", now=1789000000,
        kind="draft", draft_id="AAMk-received",
        draft_meta_json=json.dumps({"type": "email", "sent": True,
                                    "message_id": "AAMk-received"}),
    )
    return st, g


def _tap(mode):
    resp = asyncio.run(api.api_draft_reply(1, "AAMk-received", _Req(mode)))
    return json.loads(resp.body)


def _reply_rows(st):
    import sqlite3
    c = sqlite3.connect(str(st.db_path))
    rows = c.execute("SELECT draft_id, draft_meta_json FROM vulcan_thread_messages "
                     "WHERE kind='draft' AND draft_id != 'AAMk-received'").fetchall()
    return [(d, json.loads(m)) for d, m in rows]


def test_second_tap_reuses_the_open_reply(tmp_path, monkeypatch):
    st, g = _setup(tmp_path, monkeypatch)
    first = _tap("reply_all")
    second = _tap("reply_all")
    assert first["ok"] and second["ok"]
    assert second["reused"] is True
    assert second["draft_id"] == first["draft_id"]
    assert second["row_id"] == first["row_id"]
    assert g.created == ["createReplyAll"], "a repeat tap must not hit Exchange again"
    rows = _reply_rows(st)
    assert len(rows) == 1
    assert rows[0][1]["reply_to"] == "AAMk-received"


def test_mode_switch_replaces_the_reply_and_keeps_typed_text(tmp_path, monkeypatch):
    st, g = _setup(tmp_path, monkeypatch)
    first = _tap("reply")
    st.update_vulcan_draft(1, first["draft_id"], draft_meta_json=json.dumps(
        {**_reply_rows(st)[0][1], "body": "Thanks Jordan"}))
    second = _tap("reply_all")
    assert not second.get("reused")
    assert second["draft_id"] != first["draft_id"]
    assert g.deleted == [first["draft_id"]]
    assert g.bodies[second["draft_id"]] == "Thanks Jordan"
    rows = _reply_rows(st)
    assert [d for d, _ in rows] == [second["draft_id"]]
    assert rows[0][1]["supersedes"] == [first["draft_id"]]


def test_after_a_send_the_next_tap_starts_a_new_reply(tmp_path, monkeypatch):
    st, g = _setup(tmp_path, monkeypatch)
    first = _tap("reply_all")
    meta = _reply_rows(st)[0][1]
    st.update_vulcan_draft(1, first["draft_id"], draft_meta_json=json.dumps({**meta, "sent": True}))
    second = _tap("reply_all")
    assert not second.get("reused")
    assert second["draft_id"] != first["draft_id"]
    assert g.deleted == []
