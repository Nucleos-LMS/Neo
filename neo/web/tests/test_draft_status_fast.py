"""GET /drafts/{id}/status: fewer Graph calls, a short single-flight cache,
and invalidation on every route that changes a draft.

Prod healthz showed this poll at 3.6-8 s (p50 5.8 s). Each poll made three
SEQUENTIAL Graph calls: get_mail (sent?), list_attachments, then get_mail
AGAIN for the live mirror, and every open card polls every 5 s. These drive
the REAL ``ms_graph.GraphClient`` with its transport seam faked, so the call
counts are what would reach Microsoft.
"""
from __future__ import annotations

import inspect
import json
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.domain import ms_graph  # noqa: E402
import neo.web.routes.api as api  # noqa: E402
from neo.domain import provider_breaker  # noqa: E402

SCOPE = "owner@example.org"
REAL_ID = "AAMkADraftStatusFastTestId"

ATTS = [
    {"@odata.type": "#microsoft.graph.fileAttachment", "id": "att1",
     "name": "plan.pdf", "contentType": "application/pdf", "size": 10, "isInline": False},
    {"@odata.type": "#microsoft.graph.fileAttachment", "id": "att2",
     "name": "logo.png", "contentType": "image/png", "size": 5, "isInline": True},
]
MSG = {
    "id": REAL_ID, "isDraft": True, "subject": "Hello there",
    "toRecipients": [{"emailAddress": {"address": "pat@example.org"}}],
    "ccRecipients": [{"emailAddress": {"address": "lee@example.org"}}],
    "body": {"contentType": "text", "content": "Body text"},
}
EXPECTED = {
    "sent": False, "scheduled_at": None,
    "attachments": [{"id": "att1", "name": "plan.pdf", "size": 10,
                     "contentType": "application/pdf", "inline": False}],
    "draft": {"subject": "Hello there", "to": ["pat@example.org"],
              "cc": ["lee@example.org"], "body": "Body text"},
}


class FakeStore:
    def __init__(self, meta: dict):
        self.meta = dict(meta)
        self.body = meta.get("body") or ""

    def get_task(self, task_number):
        return {"task_number": task_number, "owner_email": SCOPE}

    def get_user(self, email):
        return {"email": email, "role": "member"}  # a guest may not edit a card

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_id": draft_id, "body": self.body,
                "draft_meta_json": json.dumps(self.meta), "created_at": 1}

    def get_scheduled_draft_send(self, task_number, draft_id):
        return None

    def update_vulcan_draft(self, task_number, draft_id, **kw):
        if "draft_meta_json" in kw:
            self.meta = json.loads(kw["draft_meta_json"])

    def claimed_sent_message_ids(self, task_number):
        return set()


class Transport:
    """Fake ``_http_request``: answers by URL and records every call."""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.msg = dict(MSG)

    def __call__(self, method, url, *, data=None, json_body=None, headers=None):
        with self.lock:
            self.calls.append((method, url))
        if self.delay:
            time.sleep(self.delay)
        path = url.split("?", 1)[0]
        if path.endswith("/attachments"):
            body = {"value": ATTS}
        elif "%24expand=attachments" in url or "$expand=attachments" in url:
            body = dict(self.msg, attachments=ATTS)
        else:
            body = dict(self.msg)
        s = json.dumps(body)
        return 200, s, s.encode()


class Req:
    async def json(self):
        return {"subject": "x"}


@pytest.fixture()
def harness(monkeypatch, tmp_path):
    provider_breaker.reset()
    api._graph_breaker_reset()
    monkeypatch.setattr(api, "_user_from_session", lambda request: {"email": SCOPE})
    monkeypatch.setattr(api, "_scope", lambda request: SCOPE)
    monkeypatch.setattr(api, "_can_access", lambda task, request: True)
    state: dict = {"transport": Transport()}
    monkeypatch.setattr(api, "_scoped_store", lambda request: state["store"])

    def _client(request, key, scoped=False):
        # Both the unscoped and the scoped client read the SAME token file:
        # the primary user's case, where both are one mailbox.
        g = ms_graph.GraphClient(token_path=tmp_path / "tok.json",
                                 flag_path=tmp_path / "flag", require_flag=False)
        monkeypatch.setattr(g, "_access_token", lambda: "tok")
        g._http_request = state["transport"]
        return g.for_polling(key)

    monkeypatch.setattr(api, "_poll_graph", _client)
    state["store"] = FakeStore({
        "type": "email", "draft_id": REAL_ID, "subject": "Hello there",
        "to": ["pat@example.org"], "body": "Body text",
    })
    yield state
    provider_breaker.reset()
    api._graph_breaker_reset()


def _status(task=3385, draft="card-1"):
    resp = api.api_draft_status(task, draft, Req())
    return resp.status_code, json.loads(resp.body)


# ---- fewer Graph calls ------------------------------------------------------


def test_one_poll_is_one_graph_call_with_the_same_response_shape(harness):
    t = harness["transport"]
    code, body = _status()
    assert code == 200
    assert body == EXPECTED
    assert len(t.calls) == 1, t.calls
    assert "%24expand=attachments" in t.calls[0][1]
    # Metadata only: the nested $select keeps file bytes out of the response.
    assert "contentBytes" not in t.calls[0][1]


def test_without_expand_support_the_mirror_reuses_the_first_read(harness, monkeypatch):
    """The reuse alone, on a client with only get_mail/list_attachments:
    2 calls per poll, not 3 (the mirror used to read the draft again)."""
    counts = {"get_mail": 0, "list_attachments": 0}

    class Plain:
        token_path = "/same/token.json"
        graph_base = "https://graph.example.org/v1.0"

        def get_mail(self, pid):
            counts["get_mail"] += 1
            return dict(MSG)

        def list_attachments(self, pid):
            counts["list_attachments"] += 1
            return list(ATTS)

    monkeypatch.setattr(api, "_poll_graph", lambda request, key, scoped=False: Plain())
    code, body = _status()
    assert code == 200
    assert body == EXPECTED
    assert counts == {"get_mail": 1, "list_attachments": 1}


def test_a_different_mailbox_still_reads_its_own_copy(harness, monkeypatch, tmp_path):
    """A requester whose scoped client is NOT the unscoped mailbox keeps the
    mirror's own read (one expanded call each, not three)."""
    t = harness["transport"]

    def _client(request, key, scoped=False):
        name = "scoped.json" if scoped else "primary.json"
        g = ms_graph.GraphClient(token_path=tmp_path / name,
                                 flag_path=tmp_path / "flag", require_flag=False)
        monkeypatch.setattr(g, "_access_token", lambda: "tok")
        g._http_request = t
        return g.for_polling(key)

    monkeypatch.setattr(api, "_poll_graph", _client)
    code, body = _status()
    assert body == EXPECTED
    assert len(t.calls) == 2


def test_expand_rejected_with_400_falls_back_to_two_calls(tmp_path, monkeypatch):
    calls = []

    def transport(method, url, *, data=None, json_body=None, headers=None):
        calls.append(url)
        if "%24expand" in url:
            return 400, '{"error":{"code":"BadRequest"}}', b""
        if url.split("?", 1)[0].endswith("/attachments"):
            s = json.dumps({"value": ATTS})
        else:
            s = json.dumps(MSG)
        return 200, s, s.encode()

    g = ms_graph.GraphClient(token_path=tmp_path / "t.json", flag_path=tmp_path / "f",
                             require_flag=False)
    monkeypatch.setattr(g, "_access_token", lambda: "tok")
    g._http_request = transport
    m = g.get_mail_with_attachments(REAL_ID)
    assert m["subject"] == "Hello there"
    assert [a["id"] for a in m["attachments"]] == ["att1", "att2"]
    assert len(calls) == 3


def test_a_404_still_reads_as_a_missing_draft(harness, monkeypatch):
    t = harness["transport"]
    orig = t.__call__

    def not_found(method, url, **kw):
        t.calls.append((method, url))
        if "/me/messages/" in url and "sentitems" not in url:
            return 404, '{"error":{"code":"ErrorItemNotFound"}}', b""
        s = json.dumps({"value": []})
        return 200, s, s.encode()

    harness["transport"] = not_found
    code, body = _status()
    assert code == 200
    assert body.get("draft_missing") is True
    assert body.get("attachments") == []
    assert "degraded" not in body
    del orig


# ---- cache + single-flight ----------------------------------------------------


def test_concurrent_polls_share_one_graph_round(harness):
    t = harness["transport"]
    t.delay = 0.3
    out: list = []
    barrier = threading.Barrier(6)

    def poll():
        barrier.wait()
        out.append(_status())

    threads = [threading.Thread(target=poll) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert len(out) == 6
    assert all(code == 200 and body == EXPECTED for code, body in out)
    assert len(t.calls) == 1, f"{len(t.calls)} Graph calls for 6 concurrent polls"


def test_a_poll_inside_the_ttl_is_served_from_cache_and_expires(harness, monkeypatch):
    t = harness["transport"]
    _status()
    _status()
    assert len(t.calls) == 1
    monkeypatch.setattr(api, "_STATUS_TTL_S", 0.0)
    _status()
    assert len(t.calls) == 2


def test_cache_is_per_requester_scope(harness, monkeypatch):
    t = harness["transport"]
    _status()
    monkeypatch.setattr(api, "_graph_breaker_key", lambda request: "other@example.org")
    _status()
    assert len(t.calls) == 2


def test_invalidate_forces_a_fresh_round_and_reflects_the_change(harness):
    t = harness["transport"]
    _status()
    t.msg["subject"] = "Edited in Outlook"
    _, cached = _status()
    assert cached["draft"]["subject"] == "Hello there"
    api.draft_status_invalidate(3385, "card-1")
    _, body = _status()
    assert body["draft"]["subject"] == "Edited in Outlook"
    assert len(t.calls) == 2


def test_a_changed_draft_row_misses_the_cache(harness):
    """The agent re-emitting the card, or the scheduler marking it sent,
    changes the stored row: the next poll must not serve the old answer."""
    t = harness["transport"]
    _status()
    harness["store"].meta["subject"] = "Re-emitted"
    _status()
    assert len(t.calls) == 2


def test_invalidation_mid_flight_keeps_the_stale_result_out_of_the_cache(harness):
    t = harness["transport"]
    t.delay = 0.3
    th = threading.Thread(target=_status)
    th.start()
    time.sleep(0.1)
    api.draft_status_invalidate(3385, "card-1")
    th.join(5)
    t.delay = 0.0
    _status()
    assert len(t.calls) == 2, "a poll after the edit reused the pre-edit round"


def test_degraded_answers_are_not_cached(harness):
    t = harness["transport"]

    def outage(method, url, **kw):
        t.calls.append((method, url))
        return 503, "{}", b"{}"

    harness["transport"] = outage
    _, body = _status()
    assert body.get("degraded") == "microsoft"
    assert not api._STATUS_CACHE


# ---- invalidation on the routes that change a draft ----------------------------


MUTATING = ("api_draft_send", "api_draft_schedule", "api_draft_unschedule",
            "api_draft_attachment_add", "api_draft_attachment_delete",
            "api_draft_edit", "api_draft_discard")


@pytest.mark.parametrize("name", MUTATING)
def test_every_mutating_route_invalidates_and_keeps_its_signature(name):
    fn = getattr(api, name)
    assert getattr(fn, "_invalidates_draft_status", False), name
    params = list(inspect.signature(fn).parameters)
    assert params[:2] == ["task_number", "draft_id"], params
    assert "request" in params


def test_edit_route_invalidates_so_the_next_poll_is_fresh(harness, monkeypatch):
    import asyncio
    t = harness["transport"]
    _status()
    monkeypatch.setattr(api, "_update_task_draft",
                        lambda **kw: {"ok": True, "draft_id": kw["draft_id"]})
    asyncio.run(api.api_draft_edit(task_number=3385, draft_id="card-1", request=Req()))
    _status()
    assert len(t.calls) == 2


def test_a_poll_racing_the_edit_does_not_outlive_it(harness, monkeypatch):
    """A poll that lands WHILE the edit runs caches the pre-edit answer; the
    route must invalidate again on the way out, not just on the way in."""
    import asyncio
    t = harness["transport"]

    def _update(**kw):
        _status()  # the card's poll, racing the PATCH
        return {"ok": True, "draft_id": kw["draft_id"]}

    monkeypatch.setattr(api, "_update_task_draft", _update)
    asyncio.run(api.api_draft_edit(task_number=3385, draft_id="card-1", request=Req()))
    assert len(t.calls) == 1
    _status()
    assert len(t.calls) == 2, "the poll after the edit was served the racing poll's cache"


def test_discard_route_invalidates(harness, monkeypatch):
    t = harness["transport"]
    _status()
    monkeypatch.setattr(api, "_discard_task_draft", lambda **kw: {"ok": True})
    api.api_draft_discard(task_number=3385, draft_id="card-1", request=Req())
    _status()
    assert len(t.calls) == 2


def test_send_route_invalidates_even_when_it_fails(harness, monkeypatch):
    """A send that raises midway may still have sent: never keep a cached
    'not sent' answer past it."""
    import asyncio
    t = harness["transport"]
    _status()
    monkeypatch.setattr(api, "_user_from_session",
                        lambda request: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        asyncio.run(api.api_draft_send(task_number=3385, draft_id="card-1", request=Req()))
    monkeypatch.setattr(api, "_user_from_session", lambda request: {"email": SCOPE})
    _status()
    assert len(t.calls) == 2


# ---- slow-poll log -------------------------------------------------------------


def test_a_slow_poll_logs_each_graph_call(harness, monkeypatch, caplog):
    monkeypatch.setattr(api, "_STATUS_SLOW_S", 0.0)
    with caplog.at_level(logging.INFO, logger="neo.web.api"):
        _status()
    lines = [r.getMessage() for r in caplog.records if "draft-status slow" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "task=3385" in lines[0] and "draft=card-1" in lines[0]
    assert "get_mail=" in lines[0]
    assert "pat@example.org" not in lines[0]


def test_a_fast_poll_logs_nothing(harness, caplog):
    with caplog.at_level(logging.INFO, logger="neo.web.api"):
        _status()
    assert not [r for r in caplog.records if "draft-status slow" in r.getMessage()]


def test_the_sent_items_scan_calls_are_timed_and_attributes_pass_through():
    class G:
        token_path = "/t.json"

        def list_mail(self, **kw):
            return [kw["folder"]]

        def get_mail(self, i):
            return {"id": i}

    t: list = []
    g = api._TimedGraph.wrap(G(), t)
    assert api._TimedGraph.wrap(g, t) is g, "wrapping twice must not nest"
    assert g.token_path == "/t.json"
    assert g.list_mail(folder="sentitems", top=20) == ["sentitems"]
    assert g.get_mail("m1") == {"id": "m1"}
    assert [name for name, _ in t] == ["list_sent", "get_sent"]
