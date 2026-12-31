"""The inbox-reply broker only cc's echo@ when the owner asked it to.

The broker (neo/web/routes/broker.py) is the path behind every Home-dashboard
"Reply with Neo" draft, and it used to append neo@example.com to the Cc of
every draft it created. the super admin: don't — unless the user turned on
``email_cc_echo`` for themselves.

Fakes the two things the route reaches for (the owner's ms_graph token and the
Graph client) so the recipient decision is the only thing under test.
"""
from __future__ import annotations

import asyncio
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import time
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

from neo.web.routes import broker as B  # noqa: E402

OWNER = "alex@example.com"
ECHO_ADDR = "neo@example.com"


class FakeGraph:
    """A Graph double that keeps the draft's recipients — the field under test."""

    def __init__(self, *_a, **_kw):
        self.draft = {"id": "d1", "subject": "Re: Doc index",
                      "toRecipients": [{"emailAddress": {"address": "member_f@agency.test"}}],
                      "ccRecipients": [{"emailAddress": {"address": "member_g@agency.test"}}]}

    def create_draft(self, **_kw):
        return self.draft

    def get_mail(self, _mid):
        return self.draft

    def update_draft(self, _mid, **kw):
        if "cc" in kw:
            self.draft["ccRecipients"] = [
                {"emailAddress": {"address": a}} for a in (kw["cc"] or [])
            ]
        return self.draft


class FakeRequest:
    """Loopback request with no proxy headers — what _is_local() demands."""

    def __init__(self, app, payload, token: str | None = None):
        self.app = app
        self.client = types.SimpleNamespace(host="127.0.0.1")
        # Now the broker believes the turn's principal token, not
        # the body: a loopback call with no token is a 403.
        self.headers: dict[str, str] = {"X-Neo-Turn-Token": token} if token else {}
        self._payload = payload

    async def json(self):
        return self._payload


@pytest.fixture
def app(tmp_path, monkeypatch):
    from neo.core.storage import Store
    store = Store(tmp_path / "state.db")
    store.get_or_create_task(
        thread_ts="web-1", session_uuid="s1", conversation_id="web-1",
        local_task_id="web-1", user_message="reply to this", now=int(time.time()),
        task_kind="dm_claude", owner_email=OWNER,
    )
    # The owner "has" a connected mailbox, and Graph is the fake above.
    tok = tmp_path / "ms_graph.json"
    tok.write_text("{}")
    _modswap(monkeypatch, "connections",
                        types.SimpleNamespace(token_path=lambda *_a, **_k: tok))
    _modswap(monkeypatch, "ms_graph",
                        types.SimpleNamespace(GraphClient=FakeGraph))
    return types.SimpleNamespace(state=types.SimpleNamespace(store=store)), store


def _draft_cc(app_and_store):
    app, _store = app_and_store
    from neo.core import turn_principal as tp
    tn = _store.get_task_by_thread_ts("web-1")["task_number"]
    req = FakeRequest(app, {"workspace": "thread-web-1", "message_id": "m1",
                            "body": "Here you go."}, token=tp.mint(tn, OWNER))
    resp = asyncio.run(B.broker_inbox_draft(req))
    import json
    out = json.loads(resp.body.decode())
    assert out.get("ok"), out
    return [a.lower() for a in out["cc"]]


def test_broker_draft_has_no_echo_cc_by_default(app):
    cc = _draft_cc(app)
    assert ECHO_ADDR not in cc
    assert "member_g@agency.test" in cc  # the humans on the thread are untouched


def test_broker_draft_cc_echo_when_owner_opts_in(app):
    _, store = app
    store.set_user_settings(OWNER, {"email_cc_echo": True}, now=int(time.time()))
    assert ECHO_ADDR in _draft_cc(app)
