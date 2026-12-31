"""Multi-model task cost.

A thread pinned to gemini-4-carbon or gpt-6.3-astra used to show $0.00 and
0 turns forever: agent_loop._ledger_step returned early for every
non-Anthropic spec, providers.run_external's one-shot ledger did the same,
and runner.py marked every external result ``spend_ledgered`` so settle
wrote nothing either. On top of that the loop's streamed requests never
asked for usage (OpenAI sends none on a stream unless
``stream_options.include_usage`` is set), so even a ledgered streamed step
would have been unpriced.

These pin, end to end through a real Store:

* every model call of an external tool-loop turn — streamed AND blocking,
  Gemini AND OpenAI — is one ``model_spend`` row priced from model_prices
  (cached prompt tokens at the cache rate, Gemini's thought tokens as
  output), the task's ``cost_usd`` moves by exactly the rows' sum, and
  ``cost_turns`` moves by ONE per user turn, not one per tool step;
* streamed requests carry ``stream_options: {"include_usage": true}``; a
  provider that rejects it is retried without it and remembered;
* a call with no usage is ledgered UNPRICED (usd NULL), never as $0, and
  does not move the task total;
* the one-shot path (no tools) ledgers every provider too;
* a member's own key is payer ``byok:<email>`` and not billable to the org.
"""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from neo.core import agent_loop, model_prices, providers, storage
from neo.domain import model_routing

USER = "owner@example.org"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def st(tmp_path, monkeypatch):
    """A real Store as the ledger's default store, a task row, keys in env
    (so payer is ``org``), and the stream-usage rejection memo reset."""
    store = storage.Store(tmp_path / "state.db", _system_context=True)
    monkeypatch.setattr(model_routing, "_default_store", lambda: store)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(providers, "_STREAM_USAGE_REJECTED", set())
    monkeypatch.delenv("NEO_EXTERNAL_STREAM", raising=False)
    monkeypatch.delenv("ECHO_EXTERNAL_STREAM", raising=False)
    return store


@pytest.fixture
def task(st):
    tn, _ = st.get_or_create_task(
        thread_ts="web-multimodel-cost", session_uuid="u1",
        conversation_id=None, local_task_id=None,
        user_message="hi", now=0, task_kind="dm_claude")
    assert st.get_task(tn)["cost_usd"] == 0.0
    return tn


def _rows(st, tn=None):
    with st._conn() as c:  # noqa: SLF001 — test reads the ledger directly
        st._ensure_model_spend(c)  # noqa: SLF001 — an empty ledger has no table yet
        q = ("SELECT purpose, model, provider, engine, task_number, input_tokens, "
             "output_tokens, cache_read_tokens, usd, payer FROM model_spend")
        args: tuple = ()
        if tn is not None:
            q += " WHERE task_number = ?"
            args = (tn,)
        cols = ["purpose", "model", "provider", "engine", "task_number",
                "input_tokens", "output_tokens", "cache_read_tokens", "usd", "payer"]
        return [dict(zip(cols, r)) for r in c.execute(q + " ORDER BY id", args).fetchall()]


def _price(model, inp, out, cached=0):
    return model_prices.usd_for(model, inp, out, cached)


# ---------------------------------------------------------------------------
# a fake OpenAI-compatible server (SSE + blocking)
# ---------------------------------------------------------------------------

class _SSE:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return iter(self.lines)

    def __exit__(self, *a):
        return False


def _sse(events, done=True):
    lines = []
    for e in events:
        lines += [b"data: " + json.dumps(e).encode() + b"\n", b"\n"]
    if done:
        lines += [b"data: [DONE]\n", b"\n"]
    return _SSE(lines)


def _usage(prompt, completion, cached=0, total=None):
    u = {"prompt_tokens": prompt, "completion_tokens": completion,
         "total_tokens": total if total is not None else prompt + completion}
    if cached:
        u["prompt_tokens_details"] = {"cached_tokens": cached}
    return u


class FakeServer:
    """Step 1 calls read_file; every later step answers in text. Each step
    reports the next usage from ``usages`` (None = the server sends no
    usage block). Streamed usage arrives only when the request asked for it
    (OpenAI's real behaviour) unless ``usage_always``."""

    def __init__(self, workspace, usages, *, usage_always=False,
                 reject_stream_options=False):
        self.ws = workspace
        self.usages = list(usages)
        self.usage_always = usage_always
        self.reject = reject_stream_options
        self.stream_bodies: list[dict] = []
        self.blocking_bodies: list[dict] = []
        self.calls = 0
        self.served_usage: list = []

    def _next(self):
        i = self.calls
        self.calls += 1
        u = self.usages[i] if i < len(self.usages) else self.usages[-1]
        self.served_usage.append(u)
        return i, u

    def _message(self, i):
        if i == 0:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "read_file",
                             "arguments": json.dumps({"path": "notes.txt"})}}]}, "tool_calls"
        return {"role": "assistant", "content": "The file says hello."}, "stop"

    # agent_loop._open_stream(spec, key, body, timeout)
    def open_stream(self, spec, key, body, timeout_sec):
        if self.reject and "stream_options" in body:
            raise urllib.error.HTTPError(
                spec["base"], 400, "Bad Request", {},
                io.BytesIO(b'{"error": {"message": "Unknown name \\"stream_options\\": '
                           b'Cannot find field."}}'))
        self.stream_bodies.append(json.loads(json.dumps(body)))
        i, u = self._next()
        msg, finish = self._message(i)
        events = []
        if msg.get("tool_calls"):
            tc = msg["tool_calls"][0]
            events.append({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": tc["id"], "type": "function",
                 "function": tc["function"]}]}}]})
        else:
            events.append({"choices": [{"index": 0, "delta": {"content": msg["content"]}}]})
        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        asked = (body.get("stream_options") or {}).get("include_usage")
        if u is not None and (asked or self.usage_always):
            events.append({"choices": [], "usage": u})   # OpenAI's final usage chunk
        return _sse(events)

    # agent_loop._post_chat(spec, key, payload, timeout)
    def post_chat(self, spec, key, payload, timeout_sec):
        self.blocking_bodies.append(payload)
        i, u = self._next()
        msg, finish = self._message(i)
        out = {"choices": [{"message": msg, "finish_reason": finish}]}
        if u is not None:
            out["usage"] = u
        return out


def _run_loop_turn(monkeypatch, st, tn, tmp_path, model, server, *, streamed=True):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "notes.txt").write_text("hello\n")
    server.ws = ws
    monkeypatch.setattr(agent_loop, "tool_policy", lambda user, store: agent_loop.OPEN)
    monkeypatch.setattr(agent_loop, "_open_stream", server.open_stream)
    if not streamed:
        # A patched _post_chat is not the stock one -> blocking steps only.
        monkeypatch.setattr(agent_loop, "_post_chat", server.post_chat)
    res = agent_loop.run_external_turn(
        model=model, system_prompt="You are a test.", context_prompt="read notes.txt",
        workspace=ws, user=USER, store=st, task_number=tn, timeout_sec=60)
    assert not res.error, res.error
    assert "hello" in (res.final_text or "")
    return res


# ---------------------------------------------------------------------------
# usage normalization + pricing
# ---------------------------------------------------------------------------

def test_openai_usage_splits_cached_prompt_tokens_out_of_input():
    u = model_routing.normalize_usage(_usage(10_000, 500, cached=8_000))
    assert u == {"input_tokens": 2_000, "output_tokens": 500,
                 "cache_read_tokens": 8_000, "cache_write_tokens": 0}
    assert model_routing.price_usage("gpt-6.3-astra", _usage(10_000, 500, cached=8_000)) == \
        _price("gpt-6.3-astra", 2_000, 500, 8_000)


def test_gemini_thought_tokens_outside_completion_bill_as_output():
    # total = prompt + completion + thoughts (Gemini's compat endpoint)
    u = model_routing.normalize_usage(_usage(1_000, 200, total=1_000 + 200 + 300))
    assert u["output_tokens"] == 500 and u["input_tokens"] == 1_000


def test_anthropic_usage_is_unchanged():
    u = model_routing.normalize_usage({"input_tokens": 10, "output_tokens": 5,
                                       "cache_read_input_tokens": 100,
                                       "cache_creation_input_tokens": 7})
    assert u == {"input_tokens": 10, "output_tokens": 5,
                 "cache_read_tokens": 100, "cache_write_tokens": 7}


def test_a_usage_block_with_no_token_counts_is_unpriced_not_zero():
    assert model_routing.normalize_usage({}) is None
    assert model_routing.normalize_usage(None) is None
    assert model_routing.price_usage("gemini-4-carbon", {}) is None


# ---------------------------------------------------------------------------
# full tool-loop turns: streamed + blocking, Gemini + OpenAI
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("model,provider", [
    ("gemini-4-carbon", "gemini"),
    ("gpt-6.3-astra", "openai"),
])
@pytest.mark.parametrize("streamed", [True, False], ids=["streamed", "blocking"])
def test_a_tool_loop_turn_ledgers_every_step_and_counts_one_turn(
        st, task, tmp_path, monkeypatch, model, provider, streamed):
    server = FakeServer(None, [_usage(12_000, 300, cached=4_000),
                               _usage(12_400, 120, cached=12_000)])
    res = _run_loop_turn(monkeypatch, st, task, tmp_path, model, server,
                         streamed=streamed)

    assert server.calls >= 2                       # a tool step + the answer
    rows = _rows(st, task)
    assert len(rows) == server.calls               # one row per model call
    expected = 0.0
    for row, u in zip(rows, server.served_usage):
        n = model_routing.normalize_usage(u)
        want = _price(model, n["input_tokens"], n["output_tokens"], n["cache_read_tokens"])
        assert row["usd"] == pytest.approx(want)
        assert row["provider"] == provider and row["model"] == model
        assert row["engine"] == "neo_loop" and row["payer"] == "org"
        assert row["cache_read_tokens"] == n["cache_read_tokens"]
        expected += want
    assert expected > 0

    t = st.get_task(task)
    assert t["cost_usd"] == pytest.approx(expected)
    assert t["cost_turns"] == 1                    # ONE user turn, many steps
    assert res.cost_usd == pytest.approx(expected)

    if streamed:
        assert server.stream_bodies, "the loop should have streamed"
        for b in server.stream_bodies:
            assert b["stream"] is True
            assert b["stream_options"] == {"include_usage": True}
    else:
        assert not server.stream_bodies


def test_two_user_turns_count_two_turns_and_sum_their_cost(st, task, tmp_path, monkeypatch):
    s1 = FakeServer(None, [_usage(1_000, 100), _usage(1_100, 50)])
    r1 = _run_loop_turn(monkeypatch, st, task, tmp_path, "gemini-4-carbon", s1)
    s2 = FakeServer(None, [_usage(2_000, 100), _usage(2_100, 80)])
    r2 = _run_loop_turn(monkeypatch, st, task, tmp_path, "gemini-4-carbon", s2)
    t = st.get_task(task)
    assert t["cost_turns"] == 2
    assert t["cost_usd"] == pytest.approx(r1.cost_usd + r2.cost_usd)
    assert len(_rows(st, task)) == s1.calls + s2.calls


def test_runner_settle_adds_nothing_on_top_of_the_loop_rows(st, task, tmp_path, monkeypatch):
    from neo.core import spawn_options
    server = FakeServer(None, [_usage(5_000, 100), _usage(5_100, 60)])
    res = _run_loop_turn(monkeypatch, st, task, tmp_path, "gpt-6.3-astra", server)
    res.spend_ledgered = True                      # what runner.py sets
    before = st.get_task(task)
    assert spawn_options.record_turn_cost(st, task, res) == 0.0
    after = st.get_task(task)
    assert after["cost_usd"] == before["cost_usd"]
    assert after["cost_turns"] == before["cost_turns"] == 1
    assert len(_rows(st, task)) == server.calls


# ---------------------------------------------------------------------------
# fallback safety
# ---------------------------------------------------------------------------

def test_a_provider_that_rejects_stream_options_is_retried_without_it(
        st, task, tmp_path, monkeypatch):
    # The provider 400s on the field but sends usage on its own anyway.
    server = FakeServer(None, [_usage(3_000, 90), _usage(3_100, 40)],
                        usage_always=True, reject_stream_options=True)
    _run_loop_turn(monkeypatch, st, task, tmp_path, "gemini-4-carbon", server)
    assert server.stream_bodies, "streaming kept working after the rejection"
    assert all("stream_options" not in b for b in server.stream_bodies)
    assert "gemini" in providers._STREAM_USAGE_REJECTED   # remembered
    rows = _rows(st, task)
    assert len(rows) == server.calls                     # the 400 generated nothing
    assert all(r["usd"] and r["usd"] > 0 for r in rows)
    assert st.get_task(task)["cost_turns"] == 1
    # Later requests never send it again.
    assert "stream_options" not in providers.stream_body(
        providers.PROVIDERS["gemini"], {"stream": True})
    # Other providers are untouched by gemini's rejection.
    assert providers.stream_body(providers.PROVIDERS["openai"], {"stream": True})[
        "stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("streamed", [True, False], ids=["streamed", "blocking"])
def test_no_usage_is_ledgered_unpriced_never_zero(st, task, tmp_path, monkeypatch, streamed):
    server = FakeServer(None, [None, None])
    res = _run_loop_turn(monkeypatch, st, task, tmp_path, "gpt-6.3-astra", server,
                         streamed=streamed)
    rows = _rows(st, task)
    assert len(rows) == server.calls >= 2
    assert all(r["usd"] is None for r in rows)          # NULL, not 0.0
    t = st.get_task(task)
    assert t["cost_usd"] == 0.0 and t["cost_turns"] == 0  # nothing priced
    assert res.cost_usd == 0.0
    assert res.cost_unpriced_calls == server.calls
    summary = st.model_spend_summary(since=0)
    assert summary["unpriced_calls"] == server.calls


def test_partly_unpriced_turn_counts_once_and_sums_only_priced(st, task, tmp_path, monkeypatch):
    server = FakeServer(None, [None, _usage(2_000, 100)])
    _run_loop_turn(monkeypatch, st, task, tmp_path, "gemini-4-carbon", server)
    rows = _rows(st, task)
    assert rows[0]["usd"] is None and rows[1]["usd"] > 0
    t = st.get_task(task)
    assert t["cost_turns"] == 1
    assert t["cost_usd"] == pytest.approx(rows[1]["usd"])


def test_an_unknown_model_is_unpriced_not_zero(st, task, monkeypatch):
    spec = providers.PROVIDERS["openrouter"]
    with providers.turn_spend("org") as ts:
        usd = providers.ledger_call(spec, "k", model="some/unrated-model",
                                    usage=_usage(1_000, 10), task_number=task,
                                    purpose="neo_loop_step", engine="neo_loop")
    assert usd is None and ts.unpriced_calls == 1
    (row,) = _rows(st, task)
    assert row["usd"] is None and row["input_tokens"] == 1_000
    assert st.get_task(task)["cost_turns"] == 0


def test_a_4xx_rejected_step_is_not_ledgered(st, task):
    class Rejected(Exception):
        code = 400
    spec = providers.PROVIDERS["gemini"]
    agent_loop._ledger_step(spec, "k", {"model": "gemini-4-carbon"}, 0.0,
                            exc=Rejected(), task_number=task)
    assert _rows(st, task) == []


def test_a_5xx_failed_step_is_ledgered_unpriced(st, task):
    class Boom(Exception):
        code = 503
    spec = providers.PROVIDERS["gemini"]
    agent_loop._ledger_step(spec, "k", {"model": "gemini-4-carbon"}, 0.0,
                            exc=Boom(), task_number=task)
    (row,) = _rows(st, task)
    assert row["usd"] is None and row["provider"] == "gemini"


# ---------------------------------------------------------------------------
# one-shot (tool-less) path: providers.run_external
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(self.lines)


@pytest.mark.parametrize("model", ["gemini-4-carbon", "gpt-6.3-astra"])
def test_one_shot_external_turn_is_ledgered_and_asks_for_usage(st, task, monkeypatch, model):
    seen: list[dict] = []
    u = _usage(4_000, 250, cached=1_000)

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        seen.append(body)
        evts = [{"choices": [{"index": 0, "delta": {"content": "Hi there."}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
        if (body.get("stream_options") or {}).get("include_usage"):
            evts.append({"choices": [], "usage": u})
        lines = [b"data: " + json.dumps(e).encode() + b"\n" for e in evts]
        return _Resp(lines + [b"data: [DONE]\n"])

    monkeypatch.setattr(agent_loop, "tool_policy", lambda user, store: None)
    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("NEO_CARD_GATES", "0")
    res = agent_loop.run_external_turn(
        model=model, system_prompt="s", context_prompt="hello", workspace=None,
        user=USER, store=st, task_number=task, timeout_sec=30)
    assert not res.error, res.error
    assert seen and seen[0]["stream_options"] == {"include_usage": True}
    rows = _rows(st, task)
    assert len(rows) == len(seen)
    want = _price(model, 3_000, 250, 1_000)
    assert rows[0]["usd"] == pytest.approx(want) and rows[0]["engine"] == "external"
    t = st.get_task(task)
    assert t["cost_turns"] == 1
    assert t["cost_usd"] == pytest.approx(want * len(seen))
    assert res.cost_usd == pytest.approx(want * len(seen))


# ---------------------------------------------------------------------------
# who pays
# ---------------------------------------------------------------------------

def test_a_members_own_key_is_byok_and_not_billable(monkeypatch, tmp_path):
    from neo.core import connections
    keyfile = tmp_path / "gemini.json"
    keyfile.write_text(json.dumps({"api_key": "member-key"}))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(connections, "is_primary", lambda u: u == USER)
    monkeypatch.setattr(providers, "_registry_key_path", lambda p, u: keyfile)
    assert providers.payer_for("gemini", "member@example.org") == "byok:member@example.org"
    assert providers.payer_for("gemini", USER) == "org"
    assert providers.payer_for("gemini", None) == "org"
    assert providers.payer_for("anthropic", USER) is None   # the Decision decides
    monkeypatch.setenv("GEMINI_API_KEY", "operator-key")
    assert providers.payer_for("gemini", "member@example.org") == "org"


def test_anthropic_loop_steps_still_go_through_the_router_ledger(st, task, monkeypatch):
    """The Claude half keeps its Decision-keyed path (record_api_spend) and
    now also counts one turn per user turn."""
    from neo.core import spawn_options as so
    calls = []
    real = so.record_api_spend
    monkeypatch.setattr(so, "record_api_spend", lambda **k: calls.append(k) or real(**k))
    spec = providers.PROVIDERS["anthropic"]
    u = {"input_tokens": 1_000, "output_tokens": 100, "cache_read_input_tokens": 5_000}
    with providers.turn_spend(None) as ts:
        for _ in range(3):
            agent_loop._ledger_step(spec, None, {"model": "claude-sonnet-5-5"}, 0.0,
                                    data={"usage": u}, task_number=task)
    assert len(calls) == 3
    assert [c["task_turns"] for c in calls] == [1, 0, 0]
    t = st.get_task(task)
    one = _price("claude-sonnet-5-5", 1_000, 100, 5_000)
    assert t["cost_usd"] == pytest.approx(3 * one) and t["cost_turns"] == 1
    assert ts.usd == pytest.approx(3 * one)
