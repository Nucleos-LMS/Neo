"""Older thread context is never dropped silently.

Audit: the sessions journal logged ``thread_context:
summarize_older failed: Error code: 429 rate_limit_error`` 1,096 times in
three days. Later the org key returned ``400 ... You have
reached your specified API usage limits`` with access returning on the 1st.
Every failure took the same path: rolling_summary returned '' or the stale
cached summary, and build_thread_context printed ``[… N earlier turn(s)
omitted …]``. Nothing told the model the summary was missing, and nobody else
was told either. There were also two gaps nobody had noticed:

* A cached summary covers ``older[:upto]``. Until the next refresh (8 more
  turns, or longer when a refresh fails), the messages ``older[upto:]``
  appeared in NEITHER the summary NOR the 16-message recent window. The
  ``defer`` docstring said they were "still inside the verbatim recent window";
  they were not.
* There was no backoff. A key that is out until the 1st was asked again on
  every turn of every long thread.

Fixtures are synthetic.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import thread_context as tc  # noqa: E402

WHO = "owner@example.com"


class _Store:
    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get_thread_summary(self, key):
        return self.rows.get(key)

    def set_thread_summary(self, key, summary, upto, at):
        self.rows[key] = {"summary": summary, "upto_count": upto, "updated_at": at}


def _msgs(n):
    return [{"author": "member" if i % 2 else "Neo", "text": f"m{i}"} for i in range(n)]


class _Err(Exception):
    def __init__(self, msg, status=None, headers=None):
        super().__init__(msg)
        self.status_code = status

        class _R:
            pass
        self.response = _R()
        self.response.headers = headers or {}


class _Client:
    """Fails with ``exc`` (or answers ``text``), counting calls."""

    def __init__(self, exc=None, text="SUMMARY"):
        self.exc, self.text, self.calls = exc, text, 0

        outer = self

        class _Msgs:
            def create(self, **kw):
                outer.calls += 1
                if outer.exc is not None:
                    raise outer.exc

                class _B:
                    type = "text"
                    text = outer.text

                class _Resp:
                    content = [_B()]
                    usage = None
                return _Resp()
        self.messages = _Msgs()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from neo.core import intelligence as _intel
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "record_api_spend", lambda **kw: None)
    monkeypatch.setattr(_intel, "_record", lambda *a, **kw: None)
    tc._REFRESH_INFLIGHT.clear()
    getattr(tc, "_reset_cooldowns", lambda: None)()
    yield
    tc._REFRESH_INFLIGHT.clear()
    getattr(tc, "_reset_cooldowns", lambda: None)()


def _route(monkeypatch, client):
    from neo.core import intelligence as _intel

    class _D:
        attempt_id = "att-test"
        authorized = True
        meter = "api"
    monkeypatch.setattr(_intel, "_cached",
                        lambda kind, timeout, requester=None, **kw: (client, _D()))


RATE = _Err("Error code: 429 - {'type': 'error', 'error': {'type': "
            "'rate_limit_error', 'message': 'Rate limited'}}", 429,
            {"retry-after": "30"})
USAGE = _Err("Error code: 400 - {'type': 'error', 'error': {'type': "
             "'invalid_request_error', 'message': 'You have reached your "
             "specified API usage limits. You will regain access on "
             "2027-01-01 at 00:00 UTC.'}}", 400)


# --- 1. a failed first summary is a visible fallback, not '' ----------------

def test_a_failed_summary_falls_back_to_verbatim_turns_with_a_notice(monkeypatch):
    _route(monkeypatch, _Client(exc=RATE))
    stats: dict = {}
    out = tc.rolling_summary(_Store(), "web:1", _msgs(40), recent_n=16,
                             stats=stats, requester=WHO)
    assert out, "a failed summary must not degrade to '' (= 'N turns omitted')"
    assert "m0" in out, "the opening ask is kept"
    assert "m23" in out, "the turn just before the recent window is kept"
    assert "unavailable" in out and "rate limit" in out.lower()
    assert stats["summary"] == "failed"
    assert "rate limit" in stats["summary_error"].lower()


def test_the_fallback_states_what_it_left_out(monkeypatch):
    _route(monkeypatch, _Client(exc=USAGE))
    big = [{"author": "member", "text": f"turn {i} " + "x" * 2000} for i in range(60)]
    out = tc.rolling_summary(_Store(), "web:2", big, recent_n=16, requester=WHO)
    assert "turn 0 " in out and "turn 43 " in out
    assert "not shown" in out and "neo store messages" in out
    assert len(out) <= tc.FALLBACK_CHARS + 2000


def test_the_failure_is_logged_as_a_warning_naming_the_thread(monkeypatch, caplog):
    _route(monkeypatch, _Client(exc=USAGE))
    with caplog.at_level("WARNING", logger="neo.thread_context"):
        tc.rolling_summary(_Store(), "web:9", _msgs(40), recent_n=16, requester=WHO)
    assert any("web:9" in r.getMessage() and "usage limit" in r.getMessage().lower()
               for r in caplog.records)


# --- 2. the turns between the watermark and the window are not dropped ------

def test_turns_past_the_cached_watermark_are_carried_verbatim():
    st = _Store()
    st.set_thread_summary("web:3", "SUMMARY v1", 24, 0)
    # 44 messages, recent 16 -> older m0..m27; summary covers m0..m23
    out = tc.rolling_summary(st, "web:3", _msgs(44), recent_n=16, refresh_every=8)
    assert out.startswith("SUMMARY v1")
    for i in (24, 25, 26, 27):
        assert f"m{i}" in out, f"m{i} is in neither the summary nor the recent window"
    assert "m23" not in out.replace("SUMMARY v1", "")


def test_a_failed_refresh_keeps_the_old_summary_plus_the_delta(monkeypatch):
    st = _Store()
    st.set_thread_summary("web:4", "SUMMARY v1", 24, 0)
    _route(monkeypatch, _Client(exc=RATE))
    stats: dict = {}
    out = tc.rolling_summary(st, "web:4", _msgs(52), recent_n=16, refresh_every=8,
                             stats=stats, requester=WHO)
    assert out.startswith("SUMMARY v1")
    assert all(f"m{i}" in out for i in range(24, 36))
    assert stats["summary"] == "failed"
    assert st.rows["web:4"]["upto_count"] == 24, "a failure never moves the watermark"


# --- 3. backoff --------------------------------------------------------------

def test_a_usage_limit_backs_off_instead_of_calling_every_turn(monkeypatch):
    cli = _Client(exc=USAGE)
    _route(monkeypatch, cli)
    for _ in range(5):
        tc.rolling_summary(_Store(), "web:5", _msgs(40), recent_n=16, requester=WHO)
    assert cli.calls == 1, "a key that is out must not be asked again on every turn"


def test_a_rate_limit_honours_retry_after_and_then_tries_again(monkeypatch):
    cli = _Client(exc=RATE)
    _route(monkeypatch, cli)
    now = [1000.0]
    monkeypatch.setattr(tc, "_now", lambda: now[0])
    tc.rolling_summary(_Store(), "web:6", _msgs(40), recent_n=16, requester=WHO)
    tc.rolling_summary(_Store(), "web:6", _msgs(40), recent_n=16, requester=WHO)
    assert cli.calls == 1
    now[0] += 31
    cli.exc, cli.text = None, "SUMMARY ok"
    stats: dict = {}
    out = tc.rolling_summary(_Store(), "web:6", _msgs(40), recent_n=16,
                             stats=stats, requester=WHO)
    assert cli.calls == 2 and out == "SUMMARY ok" and stats["summary"] == "refreshed"


def test_one_requesters_backoff_does_not_block_another(monkeypatch):
    cli = _Client(exc=USAGE)
    _route(monkeypatch, cli)
    tc.rolling_summary(_Store(), "web:7", _msgs(40), recent_n=16, requester=WHO)
    cli.exc = None
    out = tc.rolling_summary(_Store(), "web:8", _msgs(40), recent_n=16,
                             requester="member@example.com")
    assert out == "SUMMARY" and cli.calls == 2


# --- 4. the docstring no longer claims the delta is in the window -----------

def test_defer_docstring_does_not_claim_the_delta_is_in_the_recent_window():
    assert "still inside the verbatim recent" not in (tc.rolling_summary.__doc__ or "")
