"""GET /api/tasks/{n}/drafts/{draft_id}/thread is ONE conversation call (plus
attachment metadata where a row has some), and a fresh repeat within the TTL
makes ZERO Graph calls — keyed by the reader's own mailbox scope.

The route listed the conversation, then called
get_mail for EVERY row just to read body/recipients, all sequential, so a
5-message thread was 7-12 Graph calls (1.5-5 s) on every card mount. The card
remounts often and has no client cache.

Drives the REAL ms_graph.GraphClient with its transport seam faked, so the
counts below are actual HTTP round-trips.
"""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.domain import ms_graph  # noqa: E402
import neo.web.routes.api as api  # noqa: E402
from neo.domain import provider_breaker  # noqa: E402

OWNER = "owner@example.org"
SHAREE = "sharee@example.org"
CONV = "AAQkConvThread"


def _msg(mid, *, frm, received, draft=False, atts=False, body="hello"):
    return {
        "id": mid, "conversationId": CONV,
        "sentDateTime": received, "receivedDateTime": received,
        "subject": "RE: plan", "isDraft": draft, "hasAttachments": atts,
        "from": {"emailAddress": {"name": frm.split("@")[0], "address": frm}},
        "sender": {"emailAddress": {"name": frm.split("@")[0], "address": frm}},
        "toRecipients": [{"emailAddress": {"name": "To", "address": "to@example.org"}}],
        "ccRecipients": [{"emailAddress": {"name": "Cc", "address": "cc@example.org"}}],
        "body": {"contentType": "text", "content": body},
        "bodyPreview": body,
    }


class FakeGraph:
    """The fake ``_http_request``: routes by URL, counts every round-trip.
    ``mailbox`` maps a scope to that mailbox's conversation rows, so two
    readers of one task genuinely see different mail."""

    def __init__(self, mailbox: dict[str, list[dict]]):
        self.mailbox = mailbox
        self.calls: list[tuple[str, str, str]] = []  # (scope, method, url)
        self.fail_list = False

    def transport_for(self, scope: str):
        rows = self.mailbox.get(scope, [])

        def _t(method, url, *, data=None, json_body=None, headers=None):
            self.calls.append((scope, method, url))
            path = urllib.parse.urlparse(url).path
            if path.endswith("/attachments"):
                body = {"value": [{"id": "att1", "name": "grid.xlsx",
                                   "contentType": "application/x", "size": 10,
                                   "isInline": False}]}
            elif path.endswith("/me/messages"):
                if self.fail_list:
                    body = {"error": {"code": "ErrorInvalidRequest", "message": "bad filter"}}
                    raw = json.dumps(body)
                    return 400, raw, raw.encode()
                body = {"value": rows}
            elif "/me/messages/" in path:
                mid = urllib.parse.unquote(path.rsplit("/", 1)[-1])
                body = next((r for r in rows if r["id"] == mid), {})
            else:
                body = {}
            raw = json.dumps(body)
            return 200, raw, raw.encode()

        return _t


class Store:
    def __init__(self, meta):
        self.meta = meta

    def get_task(self, task_number, **kw):
        return {"task_number": task_number, "owner_email": OWNER}

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_id": draft_id, "draft_meta_json": json.dumps(self.meta)}


class Req:
    def __init__(self, scope):
        self.scope = scope


@pytest.fixture()
def harness(monkeypatch, tmp_path):
    provider_breaker.reset()
    api._graph_breaker_reset()
    graph = FakeGraph({
        OWNER: [
            _msg("m1", frm="buyer@example.org", received="2026-12-01T10:00:00Z",
                 atts=True, body="owner-mailbox first"),
            _msg("m2", frm=OWNER, received="2026-12-02T10:00:00Z", body="owner reply"),
            _msg("d1", frm=OWNER, received="2026-12-03T10:00:00Z", draft=True,
                 body="the draft"),
        ],
        SHAREE: [
            _msg("s1", frm="buyer@example.org", received="2026-12-01T10:00:00Z",
                 body="sharee-mailbox copy"),
        ],
    })
    state = {"store": Store({"type": "email", "draft_id": "AAMkReal",
                             "conversation_key": CONV})}
    monkeypatch.setattr(api, "_user_from_session", lambda request: {"email": request.scope})
    monkeypatch.setattr(api, "_scope", lambda request: request.scope)
    monkeypatch.setattr(api, "_can_access", lambda task, request: True)
    monkeypatch.setattr(api, "_scoped_store", lambda request: state["store"])

    def _client(request, key, scoped=False):
        g = ms_graph.GraphClient(token_path=tmp_path / "tok.json",
                                 flag_path=tmp_path / "flag", require_flag=False)
        monkeypatch.setattr(g, "_access_token", lambda: "tok")
        g._http_request = graph.transport_for(request.scope)
        return g.for_polling(key)

    monkeypatch.setattr(api, "_poll_graph", _client)
    state["graph"] = graph
    yield state
    provider_breaker.reset()
    api._graph_breaker_reset()


def _get(scope, tn=4262, did="card-1"):
    resp = api.api_draft_thread(tn, did, Req(scope))
    return json.loads(resp.body)


def test_one_conversation_call_plus_attachments_no_per_row_get_mail(harness):
    g = harness["graph"]
    body = _get(OWNER)
    # 1 conversation listing + 1 attachment listing (m1 only). The old route
    # also made a get_mail per row (3 more) — 5 calls.
    assert len(g.calls) == 2, g.calls
    assert not any("/me/messages/" in urllib.parse.urlparse(u).path
                   and not urllib.parse.urlparse(u).path.endswith("/attachments")
                   for _s, _m, u in g.calls), "per-row get_mail is back"
    q = urllib.parse.parse_qs(urllib.parse.urlparse(g.calls[0][2]).query)
    sel = set(q["$select"][0].split(","))
    assert {"body", "toRecipients", "ccRecipients", "hasAttachments",
            "sentDateTime", "from", "sender", "isDraft"} <= sel
    # Same payload fields as before: draft excluded, oldest first, full rows.
    msgs = body["messages"]
    assert [m["id"] for m in msgs] == ["m1", "m2"]
    assert msgs[0]["body"] == "owner-mailbox first"
    assert msgs[0]["to"] and msgs[0]["cc"]
    assert msgs[0]["from"]["email"] == "buyer@example.org"
    assert [a["name"] for a in msgs[0]["attachments"]] == ["grid.xlsx"]
    assert msgs[1]["attachments"] == []
    assert body["errors"] == {}


def test_repeat_within_ttl_makes_zero_graph_calls(harness):
    g = harness["graph"]
    first = _get(OWNER)
    n = len(g.calls)
    second = _get(OWNER)
    assert len(g.calls) == n, f"cached trail still hit Graph: {g.calls[n:]}"
    assert second == first


def test_sharee_scope_misses_and_never_sees_owners_payload(harness):
    g = harness["graph"]
    owner_body = _get(OWNER)
    n = len(g.calls)
    sharee_body = _get(SHAREE)
    assert len(g.calls) > n, "a different mailbox scope was served from the owner's memo"
    assert all(s == SHAREE for s, _m, _u in g.calls[n:])
    assert [m["id"] for m in sharee_body["messages"]] == ["s1"]
    assert "owner-mailbox first" not in json.dumps(sharee_body)
    assert owner_body != sharee_body


def test_error_payload_is_never_cached(harness):
    g = harness["graph"]
    g.fail_list = True
    body = _get(OWNER)
    assert body["errors"].get("thread")
    n = len(g.calls)
    g.fail_list = False
    body = _get(OWNER)
    assert len(g.calls) > n, "an error payload was served from the cache"
    assert body["errors"] == {} and body["messages"]


def test_ttl_expiry_refetches(harness, monkeypatch):
    g = harness["graph"]
    clock = [1000.0]
    monkeypatch.setattr(api.time, "monotonic", lambda: clock[0])
    _get(OWNER)
    n = len(g.calls)
    clock[0] += api.THREAD_CACHE_TTL - 1
    _get(OWNER)
    assert len(g.calls) == n
    clock[0] += 2
    _get(OWNER)
    assert len(g.calls) > n


def test_changed_conversation_changes_the_key(harness):
    g = harness["graph"]
    _get(OWNER)
    n = len(g.calls)
    harness["store"].meta = dict(harness["store"].meta, conversation_key="AAQkOther")
    _get(OWNER)
    assert len(g.calls) > n


def test_list_conversation_messages_default_select_is_unchanged(tmp_path, monkeypatch):
    seen = []

    def _t(method, url, *, data=None, json_body=None, headers=None):
        seen.append(url)
        return 200, '{"value": []}', b'{"value": []}'

    g = ms_graph.GraphClient(token_path=tmp_path / "tok.json",
                             flag_path=tmp_path / "flag", require_flag=False)
    monkeypatch.setattr(g, "_access_token", lambda: "tok")
    g._http_request = _t
    g.list_conversation_messages(CONV)
    g.list_conversation_messages(CONV, select="id,body")
    sel = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["$select"][0] for u in seen]
    assert sel[0] == "id,conversationId,receivedDateTime,subject,from,sender,bodyPreview,isDraft"
    assert sel[1] == "id,body"
