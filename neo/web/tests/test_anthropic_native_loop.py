"""Goal 3 M3: Neo's loop talks to Claude over the NATIVE Messages
API with prompt caching, not the OpenAI-compatible endpoint (which caches
nothing — every tool-loop round trip re-processed the whole ~9k-token system
prompt + tool schemas + transcript; NEO-SPEED-BASELINE.md).

Pinned:
1. A ``neo/claude-*`` turn POSTs to ``/v1/messages`` with x-api-key, and puts
   ``cache_control`` on the system prompt, the last tool, and the newest
   user-role message; step 2 still carries step 1's breakpoint (rolling).
2. The translation is faithful: tool_calls <-> tool_use, tool -> tool_result,
   finish reasons, consecutive same-role merge; the loop's result is the same.
3. Streaming: text deltas reach the user as beats, tool input JSON is
   reassembled, a stream without message_stop raises (-> blocking fallback).
4. ``ECHO_NEO_ANTHROPIC_NATIVE=0`` sends the loop back to /chat/completions.
5. A tool-less request (the empty-reply backstop) carries no tool blocks.

Mutation checks: drop the ``_am.applies`` branch in agent_loop._post_chat or
_stream_chat, or the ``"dialect"`` key on providers.PROVIDERS["anthropic"]
(test 1/3 fail); drop any cache_control line (test 1 fails); drop the
tool-less textualisation (test 5 fails).
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _msg(content, stop, usage=None):
    return {"type": "message", "role": "assistant", "content": content,
            "stop_reason": stop,
            "usage": usage or {"input_tokens": 10, "output_tokens": 5}}


ORG_KEY = "sk-ant-api03-native-loop-test"
_STORE: dict = {}


@pytest.fixture
def loop(monkeypatch, tmp_path):
    from neo.core import agent_loop, providers
    from neo.core.storage import Store
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.delenv("ECHO_NEO_ANTHROPIC_NATIVE", raising=False)
    monkeypatch.delenv("NEO_NEO_ANTHROPIC_NATIVE", raising=False)
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    # Anthropic goes through THE router: a known member with no seat
    # connected => the org key pays (round 3, B).
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", ORG_KEY)
    st = Store(tmp_path / "state.db")
    st.upsert_user("a@x.com")
    monkeypatch.setitem(_STORE, "s", st)
    return agent_loop


def _wire(monkeypatch, replies, *, stream=False):
    """Fake the network under BOTH transports; record every request."""
    import urllib.request
    seen = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        seen.append({"url": req.full_url, "body": body,
                     "headers": {k.lower(): v for k, v in req.header_items()}})
        reply = replies.pop(0)
        if body.get("stream"):
            return _Resp(reply.encode())
        return _Resp(json.dumps(reply).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "1" if stream else "0")
    return seen


def _turn(loop, tmp_path, **kw):
    return loop.run_external_turn(
        model="neo/claude-opus-5-5", system_prompt="BASE PROMPT",
        context_prompt="read notes.txt", workspace=tmp_path, user="a@x.com",
        store=_STORE["s"], **kw)


def _cached(block):
    return block.get("cache_control") == {"type": "ephemeral"}


def test_loop_uses_messages_api_with_rolling_cache(loop, monkeypatch, tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    seen = _wire(monkeypatch, [
        _msg([{"type": "text", "text": "Reading."},
              {"type": "tool_use", "id": "tu1", "name": "bash",
               "input": {"command": "cat notes.txt"}}], "tool_use"),
        _msg([{"type": "text", "text": "It says hello."}], "end_turn",
             {"input_tokens": 3, "cache_read_input_tokens": 900,
              "output_tokens": 4}),
    ])
    out = _turn(loop, tmp_path)
    assert "hello" in out.final_text and not out.error
    assert len(seen) == 2
    for r in seen:
        assert r["url"].endswith("/v1/messages"), r["url"]
        assert r["headers"].get("x-api-key") == ORG_KEY
        assert "authorization" not in r["headers"]
        assert r["headers"].get("anthropic-version")
        b = r["body"]
        assert b["model"] == "claude-opus-5-5" and b["max_tokens"] > 0
        assert "max_completion_tokens" not in b
        assert b["system"][0]["text"].startswith("BASE PROMPT")
        assert _cached(b["system"][-1])
        assert _cached(b["tools"][-1])
        assert all({"name", "input_schema"} <= set(t) for t in b["tools"])
        assert all(m["role"] in ("user", "assistant") for m in b["messages"])
        assert b["messages"][0]["role"] == "user"
        assert _cached(b["messages"][-1]["content"][-1])
    step2 = seen[1]["body"]["messages"]
    # assistant turn carried the tool_use; the result came back as tool_result
    asst = [m for m in step2 if m["role"] == "assistant"][-1]
    assert any(c["type"] == "tool_use" and c["id"] == "tu1" for c in asst["content"])
    last = step2[-1]
    assert last["role"] == "user"
    tr = [c for c in last["content"] if c["type"] == "tool_result"]
    assert tr and tr[0]["tool_use_id"] == "tu1" and "hello" in tr[0]["content"]
    # rolling: step 1's breakpoint (the first user message) is still marked
    assert _cached(step2[0]["content"][-1])
    assert out.timings["cache_read_tokens"] == 900


def _sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def test_streamed_steps_post_beats_and_reassemble_tool_input(loop, monkeypatch, tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    step1 = _sse([
        {"type": "message_start", "message": {"usage": {"input_tokens": 50,
                                                          "cache_creation_input_tokens": 800}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Reading it now."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {
            "type": "tool_use", "id": "tu1", "name": "bash", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"command": "cat '}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": 'notes.txt"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ])
    step2 = _sse([
        {"type": "message_start", "message": {"usage": {"input_tokens": 5,
                                                          "cache_read_input_tokens": 850}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "It says "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello."}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ])
    seen = _wire(monkeypatch, [step1, step2], stream=True)
    beats = []
    out = _turn(loop, tmp_path, on_partial=beats.append)
    assert all(r["url"].endswith("/v1/messages") and r["body"]["stream"] for r in seen)
    assert len(seen) == 2  # no blocking fallback: both streams parsed
    assert any("Reading it now." in b for b in beats)
    tool_use = [c for m in seen[1]["body"]["messages"] if m["role"] == "assistant"
                for c in m["content"] if c["type"] == "tool_use"][0]
    assert tool_use["input"] == {"command": "cat notes.txt"}
    assert "hello" in out.final_text + " ".join(beats)
    assert out.timings["cache_read_tokens"] == 850


def test_stream_without_message_stop_raises():
    from neo.core import anthropic_messages as am
    broken = _sse([
        {"type": "message_start", "message": {"usage": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "half"}},
    ])
    orig = am._open
    am._open = lambda req, t: _Resp(broken.encode())
    try:
        with pytest.raises(am.StreamIncomplete):
            am.stream({"base": "https://x/v1"}, "k", {"model": "m", "messages": []},
                      5, lambda s: None)
    finally:
        am._open = orig


def test_kill_switch_returns_to_compat_endpoint(loop, monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_NEO_ANTHROPIC_NATIVE", "0")
    seen = _wire(monkeypatch, [{"choices": [{"message": {
        "role": "assistant", "content": "hi"}, "finish_reason": "stop"}]}])
    out = _turn(loop, tmp_path)
    assert out.final_text.strip() == "hi"
    assert seen[0]["url"].endswith("/chat/completions")


def test_translation_round_trip_and_toolless_request():
    from neo.core import anthropic_messages as am
    payload = {"model": "claude-x", "max_completion_tokens": 77, "messages": [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "a"},
        {"role": "user", "content": [{"type": "text", "text": "b"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "bash", "arguments": '{"command":"ls"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "out"},
        {"role": "user", "content": "now reply"},
    ]}
    body = am.to_request({**payload, "stop": "END"})
    assert body["max_tokens"] == 77 and "tools" not in body
    assert body["stop_sequences"] == ["END"]
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"]  # merged + alternating
    flat = [c for m in body["messages"] for c in m["content"]]
    # tool-less request: no tool blocks survive, their content does as text
    assert not [c for c in flat if c["type"] in ("tool_use", "tool_result")]
    assert any("out" in c.get("text", "") for c in flat)
    resp = am.from_response(_msg([
        {"type": "text", "text": "x"},
        {"type": "tool_use", "id": "t9", "name": "bash", "input": {"a": 1}}],
        "tool_use"))
    ch = resp["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    assert ch["message"]["content"] == "x"
    assert json.loads(ch["message"]["tool_calls"][0]["function"]["arguments"]) == {"a": 1}
    assert am.from_response(_msg([], "max_tokens"))["choices"][0]["finish_reason"] == "length"


def test_armed_turn_asks_for_independent_calls_in_one_step(loop, monkeypatch, tmp_path):
    """Pass 2 (NEO-SPEED-BASELINE.md): with caching in, Neo's remaining p90
    gap was EXTRA ROUND TRIPS (4-5 steps where Claude Code took 3), each a
    full model call. The armed loop's scope note must ask for independent
    calls batched into one response. Mutation: drop the SPEED paragraph from
    agent_loop.TOOLS_NOTE."""
    seen = _wire(monkeypatch, [_msg([{"type": "text", "text": "ok"}], "end_turn")])
    _turn(loop, tmp_path)
    system = seen[0]["body"]["system"][0]["text"]
    assert "ALL in the same response" in system
    assert "don't spend a step listing" in system
