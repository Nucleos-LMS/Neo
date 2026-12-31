"""Polled Graph routes answer 200 + ``degraded`` while Microsoft is down, and
make ZERO Graph calls while the breaker is open.

Exchange Online outage: Graph answered 502/503/504 after 3-30 s
per call. ``/drafts/{id}/status``, ``/thread`` and ``/attachments`` each make
several blocking Graph calls behind a 60 s socket timeout, every open card
polls them every 5 s, and the stacked hung polls were every connection the
browser had — the message box reported "Send timed out" against a server
answering in 20 ms.

These drive the REAL ``ms_graph.GraphClient`` with its transport seam
(``_http_request``) faked, so the poll mode and the breaker in
``neo.domain.provider_breaker`` are exercised end to end through the routes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.domain import ms_graph  # noqa: E402
import neo.web.routes.api as api  # noqa: E402
from neo.domain import provider_breaker  # noqa: E402

SCOPE = "avery@org7.example"
REAL_ID = "AAMkADAwMDAwMDAwLTAwMDAtMDAwMC0wMDAwLTAwMDAwMDAwMDAwMABGAAAAtest"


class FakeStore:
    def __init__(self, meta: dict):
        self.meta = dict(meta)

    def get_task(self, task_number):
        return {"task_number": task_number, "owner_email": SCOPE}

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_id": draft_id, "body": self.meta.get("body") or "",
                "draft_meta_json": json.dumps(self.meta), "created_at": 1}

    def get_scheduled_draft_send(self, task_number, draft_id):
        return None

    def update_vulcan_draft(self, task_number, draft_id, **kw):
        if "draft_meta_json" in kw:
            self.meta = json.loads(kw["draft_meta_json"])

    def claimed_sent_message_ids(self, task_number):
        return set()


class Transport:
    """The fake ``_http_request``: answers ``status`` with ``body`` and counts."""

    def __init__(self, status: int = 503, body: str = '{"error":{"code":"UnknownError"}}'):
        self.status = status
        self.body = body
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, *, data=None, json_body=None, headers=None):
        self.calls.append((method, url))
        return self.status, self.body, self.body.encode()


class Req:
    pass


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
        g = ms_graph.GraphClient(token_path=tmp_path / "tok.json",
                                 flag_path=tmp_path / "flag", require_flag=False)
        monkeypatch.setattr(g, "_access_token", lambda: "tok")
        g._http_request = state["transport"]  # per-instance seam, as the class documents
        return g.for_polling(key)

    monkeypatch.setattr(api, "_poll_graph", _client)
    monkeypatch.setattr(api, "_readable_message_id", lambda base, tn, did, g: REAL_ID)
    state["store"] = FakeStore({
        "type": "email", "draft_id": REAL_ID, "subject": "Hi", "to": ["a@b.c"],
        "body": "hello", "conversation_key": "AAQkConv",
    })
    yield state
    provider_breaker.reset()
    api._graph_breaker_reset()


def _call(fn, *args):
    resp = fn(*args, Req())
    return resp.status_code, json.loads(resp.body)


def test_first_5xx_trips_then_two_polled_routes_answer_degraded_with_zero_graph_calls(harness):
    t = harness["transport"]
    # The status poll meets the outage first.
    code, body = _call(api.api_draft_status, 3385, "card-1")
    assert code == 200
    assert body["degraded"] == "microsoft"
    assert body["sent"] is False
    assert "draft_missing" not in body
    assert len(t.calls) == 1, "one failing call is enough to open the breaker"
    assert provider_breaker.is_open("microsoft", SCOPE)

    # While it is open, the other polled routes answer at once, from memory,
    # and Graph is not touched.
    code, body = _call(api.api_draft_thread, 3385, "card-1")
    assert code == 200
    assert body["degraded"] == "microsoft"
    assert body["messages"] == []
    code, body = _call(api.api_draft_attachments, 3385, "card-1")
    assert code == 200
    assert body["degraded"] == "microsoft"
    assert body["attachments"] == []
    for _ in range(3):
        _call(api.api_draft_status, 3385, "card-1")
    assert len(t.calls) == 1, f"Graph was called inside the breaker window: {t.calls[1:]}"


def test_thread_route_trips_on_its_own_and_returns_degraded(harness):
    t = harness["transport"]
    code, body = _call(api.api_draft_thread, 3385, "card-1")
    assert code == 200
    assert body["degraded"] == "microsoft"
    assert body["messages"] == []
    assert len(t.calls) == 1
    code, body = _call(api.api_draft_attachments, 3385, "card-1")
    assert body["degraded"] == "microsoft"
    assert len(t.calls) == 1


def test_degraded_answers_carry_the_last_good_payload(harness):
    t = harness["transport"]
    t.status, t.body = 200, json.dumps({"value": [
        {"id": "att1", "name": "grid.xlsx", "contentType": "application/x", "size": 10, "isInline": False},
    ]})
    code, body = _call(api.api_draft_attachments, 3385, "card-1")
    assert code == 200 and "degraded" not in body
    assert [a["name"] for a in body["attachments"]] == ["grid.xlsx"]
    t.status, t.body = 503, "{}"
    code, body = _call(api.api_draft_attachments, 3385, "card-1")
    assert body["degraded"] == "microsoft"
    assert [a["name"] for a in body["attachments"]] == ["grid.xlsx"], "last known, not blank"


def test_404_is_an_answer_not_an_outage(harness):
    t = harness["transport"]
    t.status, t.body = 404, '{"error":{"code":"ErrorItemNotFound"}}'
    code, body = _call(api.api_draft_status, 3385, "card-1")
    assert code == 200
    assert "degraded" not in body
    assert body.get("draft_missing") is True
    assert not provider_breaker.is_open("microsoft", SCOPE)
    assert len(t.calls) > 1, "the Sent scan ran: a 404 keeps its meaning"


def test_breaker_scope_is_per_tenant(harness):
    t = harness["transport"]
    _call(api.api_draft_status, 3385, "card-1")
    assert provider_breaker.is_open("microsoft", SCOPE)
    assert not provider_breaker.is_open("microsoft", "someone-else@example.com")


def test_breaker_closes_after_its_window(harness):
    t = harness["transport"]
    _call(api.api_draft_status, 3385, "card-1")
    assert len(t.calls) == 1
    row = provider_breaker._STATE[("microsoft", SCOPE)]
    row["until"] = 0  # the 60 s have passed
    t.status, t.body = 200, json.dumps({"id": REAL_ID, "isDraft": True, "subject": "Hi",
                                        "toRecipients": [], "body": {"contentType": "text", "content": "hello"},
                                        "value": []})
    code, body = _call(api.api_draft_status, 3385, "card-1")
    assert code == 200 and "degraded" not in body
    assert len(t.calls) > 1


def test_poll_mode_is_opt_in_and_the_default_client_is_untouched(tmp_path):
    g = ms_graph.GraphClient(token_path=tmp_path / "t.json", flag_path=tmp_path / "f",
                             require_flag=False)
    assert g.timeout == 60.0 and g.poll_provider is None
    g.for_polling("x@y.z")
    assert g.timeout == provider_breaker.POLL_TIMEOUT and g.poll_provider == "microsoft"
    assert g.poll_scope == "x@y.z"


def test_non_poll_client_still_raises_the_real_error(monkeypatch, tmp_path):
    """A send gets the real 503, not a degraded shortcut: the breaker only
    governs poll-mode clients, and a plain client never trips it."""
    provider_breaker.reset()
    g = ms_graph.GraphClient(token_path=tmp_path / "t.json", flag_path=tmp_path / "f",
                             require_flag=False)
    monkeypatch.setattr(g, "_access_token", lambda: "tok")
    g._http_request = Transport(503, "boom")
    with pytest.raises(ms_graph.GraphAPIError) as ei:
        g.get_mail("x")
    assert not isinstance(ei.value, provider_breaker.ProviderDegraded)
    assert "HTTP 503" in str(ei.value)
    assert not provider_breaker.is_open("microsoft", "*")
    # And an open breaker does not stop it either.
    provider_breaker.trip("microsoft", "*", "test")
    with pytest.raises(ms_graph.GraphAPIError):
        g.get_mail("x")
    assert len(g._http_request.calls) == 2
    provider_breaker.reset()


def test_app_only_client_has_the_same_shape(monkeypatch):
    from neo.domain import email_app
    provider_breaker.reset()
    g = email_app.AppOnlyGraphClient(tenant_id="t", client_id="c", client_secret="s",
                                     mailbox="neo@example.com")
    monkeypatch.setattr(g, "_access_token", lambda: "tok")
    tr = Transport(502, "{}")
    g._http_request = tr
    g.for_polling("neo@example.com")
    with pytest.raises(email_app.GraphDegraded):
        g._graph_call("GET", "/users/neo@example.com/mailFolders")
    with pytest.raises(provider_breaker.ProviderDegraded):
        g._graph_call("GET", "/users/neo@example.com/mailFolders")
    assert len(tr.calls) == 1
    provider_breaker.reset()


def test_transport_failure_classification():
    g = provider_breaker.transport_failure
    assert g(RuntimeError("Graph GET /me/messages/x failed: HTTP 503: {}"))
    assert g(RuntimeError("Graph GET /me/messages/x failed: HTTP 502: (no response body)"))
    assert g(RuntimeError("Graph GET x failed: HTTP 429: throttled"))
    assert g(TimeoutError("timed out"))
    assert g(OSError("connection reset"))
    assert not g(RuntimeError("Graph GET /me/messages/x failed: HTTP 404: not found"))
    assert not g(RuntimeError("Graph GET /me/messages/x failed: HTTP 403: scope"))
    s = provider_breaker.status_is_transport_failure
    assert s(500) and s(503) and s(408) and s(429)
    assert not s(404) and not s(403) and not s(200) and not s(None)


def test_breaker_window_and_reset():
    provider_breaker.reset()
    provider_breaker.trip("microsoft", "a@b.c", "x", now=1000.0)
    assert provider_breaker.is_open("microsoft", "a@b.c", now=1000.0 + provider_breaker.BREAKER_SECS - 1)
    assert not provider_breaker.is_open("microsoft", "a@b.c", now=1000.0 + provider_breaker.BREAKER_SECS)
    provider_breaker.trip("microsoft", "a@b.c", "x", now=2000.0)
    provider_breaker.trip("slack", "a@b.c", "x", now=2000.0)
    provider_breaker.reset("microsoft")
    assert not provider_breaker.is_open("microsoft", "a@b.c", now=2000.0)
    assert provider_breaker.is_open("slack", "a@b.c", now=2000.0)
    provider_breaker.reset()
    assert not provider_breaker.is_open("slack", "a@b.c", now=2000.0)
