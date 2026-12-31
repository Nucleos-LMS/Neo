"""A failed Graph call must never look like a successful one.

A thread once reported a send that had in fact failed.

``_graph_call`` used to read:

    if status == 204 or not body:
        return None
    if status >= 400:
        raise GraphAPIError(...)

The empty-body shortcut came FIRST, so any failure Graph answered with an
empty body returned ``None`` instead of raising — and Graph does that on
plenty of them: 403 on a missing scope, 404 on a draft already consumed, most
5xx.

That made a failed send **indistinguishable from a successful one**:
``POST /messages/{id}/send`` returns 202 with an empty body on success, so the
caller saw ``None`` either way. ``ms_graph.send_draft`` returned normally,
``draft_send`` returned normally, and ``_send_task_draft`` — whose error
handling was correct all along — went on to set ``meta["sent"] = True`` and
post "✅ Sent to …". The card said sent; nothing had been sent.

It was never send-specific. Every call in the module could silently do
nothing: draft updates, calendar writes, deletes.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from neo.domain import ms_graph  # noqa: E402


def _client(status: int, body: str):
    g = ms_graph.GraphClient.__new__(ms_graph.GraphClient)
    g.graph_base = "https://graph.microsoft.com/v1.0"
    g._token = {"access_token": "tok"}
    g._access_token = lambda: "tok"
    g._http_request = lambda *a, **k: (status, body, b"")
    return g


@pytest.mark.parametrize("status", [400, 403, 404, 409, 429, 500, 502, 503])
@pytest.mark.allow_send
def test_a_failure_with_an_EMPTY_body_still_raises(status):
    """The whole bug. An empty body is not evidence of success."""
    g = _client(status, "")
    with pytest.raises(ms_graph.GraphAPIError) as e:
        g._graph_call("POST", "/me/messages/x/send", expect_json=False)
    assert str(status) in str(e.value)
    assert "no response body" in str(e.value), (
        "the message must say the body was empty, or the failure reads as a "
        "mystery when someone reads the log"
    )


@pytest.mark.parametrize("status", [400, 403, 404, 500])
@pytest.mark.allow_send
def test_a_failure_with_a_body_still_raises(status):
    g = _client(status, '{"error":{"code":"Forbidden"}}')
    with pytest.raises(ms_graph.GraphAPIError):
        g._graph_call("POST", "/me/messages/x/send", expect_json=False)


@pytest.mark.allow_send
def test_a_202_with_an_empty_body_is_success():
    """What a real send returns. It must NOT start raising."""
    assert _client(202, "")._graph_call(
        "POST", "/me/messages/x/send", expect_json=False) is None


@pytest.mark.allow_send
def test_a_204_no_content_is_success():
    assert _client(204, "")._graph_call(
        "DELETE", "/me/messages/x", expect_json=False) is None


def test_a_200_with_json_still_parses():
    assert _client(200, '{"id":"abc"}')._graph_call(
        "GET", "/me/messages/x") == {"id": "abc"}


@pytest.mark.allow_send
def test_send_draft_propagates_the_failure():
    """End of the chain: if this returns quietly, the caller marks the card
    sent and tells the user it went out."""
    g = _client(404, "")
    with pytest.raises(ms_graph.GraphAPIError):
        g.send_draft("AAMkADAwMDAwMDAw-real-looking-draft-id")


def test_the_error_check_comes_before_the_empty_body_shortcut():
    """Guard the ORDER, since restoring it looks like a harmless tidy-up."""
    import inspect
    src = inspect.getsource(ms_graph.GraphClient._graph_call)
    # CODE only: the comment above the fix quotes the old ordering verbatim to
    # explain it, and a raw index() finds the explanation first.
    src = "\n".join(ln for ln in src.splitlines()
                    if not ln.lstrip().startswith("#"))
    i_err = src.index("if status >= 400:")
    i_empty = src.index("if status == 204 or not body:")
    assert i_err < i_empty, (
        "the >=400 check must precede the empty-body return, or every "
        "empty-bodied failure silently becomes a success again"
    )
