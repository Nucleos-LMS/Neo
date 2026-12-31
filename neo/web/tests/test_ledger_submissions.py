"""D: every Claude SUBMISSION from Neo's own loop is on the
ledger -- the failed stream, the blocking fallback, an exception after
submission -- under the turn Decision's attempt id + a per-submission
suffix; a response without usage is UNPRICED, never $0. And a warm
session's ResultMessage settles under a STABLE id (re-settle = no-op)."""
from __future__ import annotations

import types

import pytest

from neo.core import agent_loop, spawn_options as so, storage

SPEC = {"slug": "anthropic", "base": "https://example.invalid/v1"}
PAYLOAD = {"model": "claude-haiku-4-5", "messages": []}


@pytest.fixture
def dec(tmp_path, monkeypatch):
    st = storage.Store(tmp_path / "state.db")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    d = so.auth_env({"PATH": "/usr/bin"}, None, st, system_job="service_helper")
    assert d.authorized
    return d


@pytest.fixture
def ledger(monkeypatch):
    rows = []
    monkeypatch.setattr(so, "record_api_spend", lambda **k: rows.append(k))
    return rows


def _blocking(monkeypatch, fn):
    # A patched _post_chat is not the stock one -> the blocking path.
    monkeypatch.setattr(agent_loop, "_post_chat", fn)


def _step(d):
    return agent_loop._chat_step_inner(SPEC, d, PAYLOAD, 30, None,
                                       deadline=10**12, task_number=7)


def test_a_blocking_submission_that_raises_is_ledgered_unpriced(dec, ledger, monkeypatch):
    def boom(*a, **k):
        raise TimeoutError("read timed out")
    _blocking(monkeypatch, boom)
    with pytest.raises(TimeoutError):
        _step(dec)
    assert len(ledger) == 1
    row = ledger[0]
    assert row["unpriced"] is True and row["decision"] is dec
    assert row["attempt_id"].startswith(dec.attempt_id + ":")
    assert row["task_number"] == 7 and row["add_to_task"] is True


def test_a_4xx_rejection_generated_nothing_and_is_not_ledgered(dec, ledger, monkeypatch):
    class Rejected(Exception):
        code = 400
    def boom(*a, **k):
        raise Rejected("bad request")
    _blocking(monkeypatch, boom)
    with pytest.raises(Rejected):
        _step(dec)
    assert ledger == []


def test_a_response_without_usage_is_unpriced_not_zero(dec, ledger, monkeypatch):
    _blocking(monkeypatch, lambda *a, **k: {"choices": []})
    _step(dec)
    assert ledger[0]["unpriced"] is True and ledger[0]["usage"] is None


def test_a_response_with_usage_is_priced_and_each_submission_has_its_own_id(dec, ledger, monkeypatch):
    usage = {"prompt_tokens": 10, "completion_tokens": 2}
    _blocking(monkeypatch, lambda *a, **k: {"choices": [], "usage": usage})
    _step(dec)
    _step(dec)
    assert [r["unpriced"] for r in ledger] == [False, False]
    assert ledger[0]["usage"] == usage
    ids = {r["attempt_id"] for r in ledger}
    assert len(ids) == 2 and all(i.startswith(dec.attempt_id + ":") for i in ids)


def test_a_failed_stream_and_its_fallback_are_two_rows(dec, ledger, monkeypatch):
    monkeypatch.setenv("NEO_EXTERNAL_STREAM", "1")

    def stream_boom(*a, **k):
        raise ConnectionResetError("stream dropped")
    monkeypatch.setattr(agent_loop, "_stream_chat", stream_boom)
    fallback = lambda *a, **k: {"choices": [], "usage": {"prompt_tokens": 1}}  # noqa: E731
    # Keep the stock identity so the stream path is taken, then fall back.
    monkeypatch.setattr(agent_loop, "_post_chat", fallback)
    monkeypatch.setattr(agent_loop, "_STOCK_POST_CHAT", fallback)

    class Streamer:
        def __init__(self, acc):
            pass
        feed = flush = lambda self, *a: None
        rollback = lambda self: 0  # noqa: E731
    monkeypatch.setattr(agent_loop, "_BlockStreamer", Streamer)
    data, streamed = agent_loop._chat_step_inner(SPEC, dec, PAYLOAD, 30, None,
                                                 deadline=10**12, task_number=7)
    assert streamed is False
    assert [r["unpriced"] for r in ledger] == [True, False]
    assert ledger[0]["attempt_id"] != ledger[1]["attempt_id"]


def test_a_warm_result_message_has_a_stable_attempt_id():
    from neo.web import neo_session
    sess = types.SimpleNamespace(task_number=42, session_id="s-1")
    msg = types.SimpleNamespace(session_id="s-1", num_turns=3, duration_ms=1200,
                                duration_api_ms=900, total_cost_usd=0.01)
    a = neo_session._result_attempt_id(msg, sess)
    assert a == neo_session._result_attempt_id(msg, sess)
    other = types.SimpleNamespace(**{**msg.__dict__, "num_turns": 4})
    assert neo_session._result_attempt_id(other, sess) != a
    assert neo_session._result_attempt_id(
        msg, types.SimpleNamespace(task_number=43, session_id="s-1")) != a
