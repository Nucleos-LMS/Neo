"""Golden set: what the task_search model layer does with each reply shape.

cr-roadmap-36f900ec item 2D, over item 2B's structured outputs.

The behaviour under grade is a distinction, not a feature: an unparseable
model reply must mean FALL BACK, never "nothing matched". Those two are
indistinguishable to the user and one of them is a confident lie — Neo
answering "no prior work on this" about a thread it has.

Thirteen reply shapes are scored in one pass, including the one that matters
most for regressions: prose that CONTAINS a bracketed digit list. That shape
is exactly what the old regex scraped successfully, so a quiet slide back to
scraping passes every other case in the file and fails only that one.

The second half of the file grades the downstream consequence — search with
no API at all — and does it with a SENTINEL, never ``!= ""``. Tests inside
Neo run where ``ANTHROPIC_API_KEY`` is already empty, so an assertion that
the key is "not empty" passes for the wrong reason and an assertion that it
IS empty proves nothing about the code under test.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from neo.core import intelligence  # noqa: E402
from neo.core import storage  # noqa: E402
from harness import grade, load_cases  # noqa: E402
from neo.web import task_search  # noqa: E402

FIX = "structured_output.json"
T0 = 1_749_945_600
# Not a real key and not empty: the only value that proves the code read the
# environment rather than finding (or failing to find) something on the box.
SENTINEL = "sk-ant-api03-EVAL-SENTINEL-not-a-real-key"

_SCHEMA = {"type": "object",
           "properties": {"task_numbers": {"type": "array",
                                           "items": {"type": "integer"}}},
           "required": ["task_numbers"], "additionalProperties": False}


class _Blk:
    def __init__(self, text):
        self.type, self.text = "text", text


class _Resp:
    def __init__(self, text, stop_reason="end_turn"):
        self.content, self.stop_reason = [_Blk(text)], stop_reason


# These evals exercise the parser, not identity: a DECLARED system job pays
# the org key (a missing requester alone is refused, round 3 C).
JOB = {"system_job": "service_helper"}


@pytest.fixture(autouse=True)
def _router_store(tmp_path, monkeypatch):
    """The router needs a store (identity + ledger) or nothing pays."""
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    st = storage.Store(tmp_path / "router-state.db")
    monkeypatch.setattr(storage, "open_default_store", lambda: st)
    return st


class _FakeClient:
    """Minimal stand-in for anthropic.Anthropic."""

    def __init__(self, reply):
        self._reply, self.kwargs = reply, None

    @property
    def messages(self):
        return self

    def create(self, **kw):
        self.kwargs = kw
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


def test_reply_shape_golden_set(monkeypatch):
    def _parse(given):
        if given.get("no_client"):
            monkeypatch.setattr(intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (None, intelligence.decision(requester, **kw)))
        else:
            if "raise" in given:
                reply = {"RuntimeError": RuntimeError("503 overloaded")}[given["raise"]]
            else:
                reply = _Resp(given["text"], given.get("stop_reason", "end_turn"))
            fake = _FakeClient(reply)
            monkeypatch.setattr(intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (fake, intelligence.decision(requester, **kw)))
        out = intelligence.complete_json("q", **JOB, purpose="task_search",
                                         max_tokens=256, schema=_SCHEMA)
        return ["failure"] if out is None else [{"parsed": out}]

    report = grade("structured_output", load_cases(FIX), _parse)
    report.assert_clean()
    assert len(report.results) >= 12


def test_the_constraint_is_actually_sent(monkeypatch):
    """Every 'failure' case above is only meaningful if the schema reached the
    API — otherwise the parser is simply strict about unconstrained prose,
    which is a different (and much weaker) guarantee."""
    seen = {}

    def _client(**kw):
        c = _FakeClient(_Resp('{"task_numbers":[7]}'))
        seen["c"] = c
        return c

    monkeypatch.setattr(intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (_client(), intelligence.decision(requester, **kw)))
    assert intelligence.complete_json("q", **JOB, purpose="task_search",
                                      max_tokens=256, schema=_SCHEMA)
    fmt = seen["c"].kwargs["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["required"] == ["task_numbers"]


# --------------------------------------------------------------------------
# The key, asserted against a sentinel
# --------------------------------------------------------------------------

def test_the_env_key_is_read(monkeypatch):
    """Positive control for the test below.

    Asserting ``api_key() != ""`` would pass on any box that happens to have
    a key and fail on this one for reasons unrelated to the code. Asserting
    it equals a value only this test could have put there proves the
    environment is the source, with no dependence on the host.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    d = intelligence.decision(**JOB)
    assert d.authorized and d.messages_headers()["x-api-key"] == SENTINEL
    assert intelligence.configured(**JOB) is True


def test_an_oauth_token_is_treated_as_no_key(monkeypatch):
    """``sk-ant-oat…`` is a Claude Code OAuth token, not a Messages API key.
    When both are exported the wrong one lands here and every fast path 401s,
    so it must read as ABSENT rather than as a key that does not work."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-" + "x" * 20)
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "service_env_value", lambda *a, **k: "")
    monkeypatch.setattr(_so, "org_card_api_key", lambda: "")
    assert not intelligence.decision(**JOB).authorized
    assert intelligence.configured(**JOB) is False


def test_search_still_works_with_no_api_at_all(tmp_path, monkeypatch):
    """The fallback the whole 'failure means fall back' contract buys.

    The key is removed AND the .env fallback is pointed at an empty file —
    otherwise this passes or fails depending on whether the box running the
    suite happens to have a deployed .env, which is exactly the kind of
    host-dependent eval that teaches people to ignore a red run.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    empty = tmp_path / "empty.env"
    empty.write_text("")
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "_service_root", lambda: tmp_path)
    monkeypatch.setattr(_so, "org_card_api_key", lambda: "")
    assert not intelligence.configured(**JOB), "precondition: the eval must see no key"

    st = storage.Store(tmp_path / "state.db")
    target, _ = st.get_or_create_task(
        thread_ts="t-h", session_uuid="s-h", conversation_id="c-h",
        local_task_id="1", user_message="Quillfern pricing for the Acme site",
        now=T0)
    for i in range(5):
        st.get_or_create_task(
            thread_ts=f"t-{i}", session_uuid=f"s-{i}", conversation_id=f"c-{i}",
            local_task_id="1", user_message=f"Deal review number {i}",
            now=T0 + 10 + i)

    monkeypatch.setattr(task_search.intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (None, task_search.intelligence.decision(requester, **kw)))
    assert task_search.search(st, "Quillfern pricing") == [target]


def test_a_hallucinated_task_number_never_reaches_the_caller(tmp_path, monkeypatch):
    """The model ranks over a candidate list; a number outside it is an
    invention, and search is one of the places an invented id would be
    rendered as a real thread link."""
    st = storage.Store(tmp_path / "state.db")
    target, _ = st.get_or_create_task(
        thread_ts="t-h", session_uuid="s-h", conversation_id="c-h",
        local_task_id="1", user_message="Quillfern pricing", now=T0)
    monkeypatch.setattr(task_search.intelligence, "complete_json",
                        lambda *a, **kw: {"task_numbers": [target, 999999]})
    assert task_search.search(st, "Quillfern pricing") == [target]
