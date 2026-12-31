"""A mailbox whose fetch failed is not re-fetched on the very next Home poll.

Regression: two deactivated accounts' Home tabs were still open. Their Graph
tokens were dead, so every poll re-ran the fetch, each attempt holding a
shared-pool thread for the full 60s Graph timeout while the request gave up
at 12s. The pool was 12 threads and every send waits on it: the app froze at
idle CPU and the composer said "Send timed out — weak connection".

Mutation check: drop the ``_inbox_backoff_active`` early return and the first
test's second call reaches the fetch and fails its AssertionError.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "inbox.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.delenv("VULCAN_DISABLE_INBOX_POLL", raising=False)
    import neo.web.routes.api as mod
    monkeypatch.setattr(mod, "_INBOX_CACHE", {})
    monkeypatch.setattr(mod, "_INBOX_FAILED", {})
    monkeypatch.setattr(mod, "_user_from_session",
                        lambda request: {"email": "zion@example.com"})

    # The route resolves the requester's own mailbox through the mail
    # interface; any provider. The fetch itself is what these
    # tests stub (asyncio.to_thread), so the account is never asked to fetch.
    class _Acct:
        key, slug, protocol = "acme_mail", "acme_mail", "microsoft_graph"

        def inbox(self, top=10):
            raise AssertionError("fetch must go through asyncio.to_thread")

    monkeypatch.setattr(mod, "_own_mailbox", lambda email, account=None: _Acct())
    return mod


def _run(mod):
    return asyncio.run(mod._source_inbox(object()))


def test_a_failed_mailbox_is_not_refetched_on_the_next_poll(api, monkeypatch):
    attempts = []

    async def dead_graph(fn, *a, **k):
        attempts.append(1)
        raise RuntimeError("Graph: token revoked")

    monkeypatch.setattr(asyncio, "to_thread", dead_graph)
    payload, health = _run(api)
    assert payload["messages"] == [] and health.get("ok") is not True
    assert attempts == [1]

    async def must_not_run(fn, *a, **k):
        raise AssertionError("a backed-off mailbox reached the pool again")

    monkeypatch.setattr(asyncio, "to_thread", must_not_run)
    payload, health = _run(api)
    assert payload.get("backoff") is True
    assert payload["connected"] is True and payload["messages"] == []


def test_a_success_clears_the_backoff(api, monkeypatch):
    api._inbox_note_failure("zion@example.com", 1000.0)
    assert api._inbox_backoff_active("zion@example.com", 1001.0)

    async def alive(fn, *a, **k):
        return [{"id": "m1"}]

    monkeypatch.setattr(asyncio, "to_thread", alive)
    # Force the fetch despite the backoff by clearing it the way time would.
    api._INBOX_FAILED["zion@example.com"]["until"] = 0.0
    payload, health = _run(api)
    assert payload["messages"] == [{"id": "m1"}]
    assert "zion@example.com" not in api._INBOX_FAILED


def test_backoff_doubles_from_five_minutes_to_an_hour(api):
    e = "x@example.com"
    waits = []
    for i in range(6):
        api._inbox_note_failure(e, 0.0)
        waits.append(api._INBOX_FAILED[e]["until"])
    assert waits == [300.0, 600.0, 1200.0, 2400.0, 3600.0, 3600.0]
    assert api._inbox_backoff_active(e, 3599.0)
    assert not api._inbox_backoff_active(e, 3600.0)
