"""neo/core/agent_loop.py — step streaming (Neo loop P1, parity-matrix row 4).

A blocking step shows the user nothing for its whole generation time. Steps
now stream over SSE; these tests pin the contract:

1. Text deltas reach ``on_partial`` WHILE the model is still generating (a
   real local SSE server holds the rest of the stream until the first beat
   has been delivered) and the beats concatenate to the exact final text.
2. Beats are paragraph BLOCKS, never raw tokens (TurnAccumulator posts each
   add_text as its own chat message).
3. Fragmented tool_calls are reassembled by index — id, name, and arguments
   split across several fragments — and the tool really runs.
4. A mid-stream disconnect (real socket close), a malformed frame, or an
   in-stream error falls back to the blocking POST for that step, and the
   aborted stream's text is rolled out of the final delivery.
5. ECHO_EXTERNAL_STREAM=0 is a kill switch: the blocking path, no SSE open.
6. A substituted ``_post_chat`` (every mocked-provider test) is authoritative:
   streaming never bypasses it to reach the network.
7. Payload / final-text compatibility with the blocking path.

Lives beside test_agent_loop.py (not inside it) so the transport lane and the
tool lane (p1tools) do not collide in one test file.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import agent_loop  # noqa: E402


# --- helpers ----------------------------------------------------------------

def _resp(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _frame(delta=None, finish=None):
    choice = {"index": 0, "delta": delta or {}}
    if finish:
        choice["finish_reason"] = finish
    return b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"


def _text_frames(chunks, finish="stop", done=True):
    out = [_frame({"content": c}) for c in chunks]
    if finish:
        out.append(_frame(finish=finish))
    if done:
        out.append(b"data: [DONE]\n\n")
    return out


class _FakeResp:
    """Stands in for the urlopen response: iterable of byte lines, a context
    manager. ``boom_after`` raises mid-iteration (a dropped connection)."""

    def __init__(self, frames, boom_after=None):
        self._lines = []
        for f in frames:
            self._lines.extend(f.splitlines(keepends=True))
        self._boom_after = boom_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for i, line in enumerate(self._lines):
            if self._boom_after is not None and i >= self._boom_after:
                raise ConnectionResetError("peer dropped the stream")
            yield line


class _Streams:
    """Scripted fake for _open_stream; records every payload it was sent."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(payload)
        if not self.responses:
            raise AssertionError("stream transport exhausted")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class _Blocking:
    """Scripted fake for the blocking POST."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(payload)
        if not self.responses:
            raise AssertionError("blocking transport exhausted")
        return self.responses.pop(0)


def _install_blocking(monkeypatch, fake):
    """Replace the blocking transport WITHOUT switching streaming off — the
    stock-identity check follows the fake (this is how the fallback is
    exercised while keeping the network out)."""
    monkeypatch.setattr(agent_loop, "_post_chat", fake)
    monkeypatch.setattr(agent_loop, "_STOCK_POST_CHAT", fake)


def _run(ws, on_partial=None, **kw):
    return agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="do it",
        workspace=ws, user="alex@example.com", store=object(),
        on_partial=on_partial, **kw,
    )


@pytest.fixture
def armed(monkeypatch, tmp_path):
    """Loop armed (super admin, key resolves), streaming at its default."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.delenv("ECHO_EXTERNAL_STREAM", raising=False)
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    return tmp_path


# --- a real local SSE endpoint -------------------------------------------------

class _SSEServer:
    """A loopback OpenAI-compatible endpoint. ``script(handler, body)`` writes
    the response; the server records request bodies."""

    def __init__(self, script):
        outer = self
        self.bodies = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.bodies.append(body)
                script(self, body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def sse_server(monkeypatch):
    servers = []

    def make(script):
        srv = _SSEServer(script)
        servers.append(srv)
        from neo.core import providers
        monkeypatch.setitem(providers.PROVIDERS["openai"], "base", srv.url)
        return srv

    yield make
    for s in servers:
        s.close()


def _sse_head(h):
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.end_headers()


# --- 1. incremental delivery, exact concatenation ------------------------------

def test_text_reaches_on_partial_during_generation(armed, sse_server):
    first_beat = threading.Event()
    seen_before_rest = []

    def script(h, body):
        assert body.get("stream") is True
        _sse_head(h)
        for f in _text_frames(["The first ", "paragraph.\n\n"], finish=None, done=False):
            h.wfile.write(f)
        h.wfile.flush()
        # Generation is still "running": hold the rest until the first beat
        # has reached on_partial — a blocking step could never pass this.
        seen_before_rest.append(first_beat.wait(10))
        for f in _text_frames(["Second ", "para", "graph."]):
            h.wfile.write(f)
        h.wfile.flush()

    srv = sse_server(script)
    beats = []

    def on_partial(t):
        beats.append(t)
        first_beat.set()

    out = _run(armed, on_partial)
    assert seen_before_rest == [True], "first beat did not arrive mid-generation"
    assert beats == ["The first paragraph.", "Second paragraph."]
    assert "\n\n".join(beats) == "The first paragraph.\n\nSecond paragraph."
    assert out.error is None
    assert len(srv.bodies) == 1  # one streamed request, no blocking re-run


def test_beats_are_paragraphs_not_tokens_and_final_matches_blocking(
        armed, monkeypatch):
    text = "Alpha beta gamma.\n\nDelta epsilon.\n\n\nZeta with a tail"
    chunks = [text[i:i + 3] for i in range(0, len(text), 3)]  # token-ish

    # Streamed, no on_partial: everything is held for the final delivery.
    monkeypatch.setattr(agent_loop, "_open_stream",
                        _Streams([_FakeResp(_text_frames(chunks))]))
    streamed = _run(armed).final_text

    # Blocking, same content.
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    _install_blocking(monkeypatch, _Blocking([_resp(content=text)]))
    blocking = _run(armed).final_text
    assert streamed == blocking == text

    # Streamed WITH on_partial: one beat per paragraph, never per token.
    monkeypatch.delenv("ECHO_EXTERNAL_STREAM")
    monkeypatch.setattr(agent_loop, "_open_stream",
                        _Streams([_FakeResp(_text_frames(chunks))]))
    beats = []
    _run(armed, beats.append)
    assert beats == ["Alpha beta gamma.", "Delta epsilon.", "\nZeta with a tail"]
    assert "\n\n".join(beats) == text


def test_open_card_marker_is_not_split_across_beats(armed, monkeypatch):
    # Splitting, not gating: this sample card has no draft_id and no ask, so
    # the card gates (test_card_gates.py) would rightly refuse it.
    monkeypatch.setenv("ECHO_CARD_GATES", "0")
    text = ('Here is the draft.\n\n[DRAFT_CARD: {"type":"email",\n\n'
            '"body":"hi"}]\n\nDone.')
    chunks = [text[i:i + 4] for i in range(0, len(text), 4)]
    monkeypatch.setattr(agent_loop, "_open_stream",
                        _Streams([_FakeResp(_text_frames(chunks))]))
    beats = []
    out = _run(armed, beats.append)
    assert beats == ["Here is the draft.", "Done."]
    # The whole marker is held for the delivery pipeline, intact.
    assert out.final_text == '[DRAFT_CARD: {"type":"email",\n\n"body":"hi"}]'


# --- 2. fragmented tool_calls ----------------------------------------------------

def test_fragmented_tool_calls_are_reassembled(armed, monkeypatch):
    ws = armed
    cmd = json.dumps({"command": "echo streamed > s.txt && cat s.txt"})
    rd = json.dumps({"path": "s.txt"})
    frames = [
        _frame({"content": "Working on it.\n\n"}),
        _frame({"tool_calls": [{"index": 0, "id": "call_A", "type": "function",
                                "function": {"name": "bash", "arguments": ""}}]}),
        _frame({"tool_calls": [{"index": 0, "function": {"arguments": cmd[:7]}}]}),
        _frame({"tool_calls": [{"index": 1, "id": "call_B", "type": "function",
                                "function": {"name": "read_", "arguments": rd[:5]}}]}),
        _frame({"tool_calls": [{"index": 0, "function": {"arguments": cmd[7:20]}}]}),
        _frame({"tool_calls": [{"index": 1, "function": {"name": "file",
                                                         "arguments": rd[5:]}}]}),
        _frame({"tool_calls": [{"index": 0, "function": {"arguments": cmd[20:]}}]}),
        _frame(finish="tool_calls"),
        b"data: [DONE]\n\n",
    ]
    streams = _Streams([_FakeResp(frames),
                        _FakeResp(_text_frames(["All ", "done."]))])
    monkeypatch.setattr(agent_loop, "_open_stream", streams)
    beats = []
    out = _run(ws, beats.append)

    assert (ws / "s.txt").read_text().strip() == "streamed"
    step2 = streams.payloads[1]["messages"]
    asst = [m for m in step2 if m["role"] == "assistant"][0]
    assert asst["content"] == "Working on it.\n\n"
    calls = asst["tool_calls"]
    assert [c["id"] for c in calls] == ["call_A", "call_B"]
    assert [c["function"]["name"] for c in calls] == ["bash", "read_file"]
    assert json.loads(calls[0]["function"]["arguments"]) == json.loads(cmd)
    assert json.loads(calls[1]["function"]["arguments"]) == json.loads(rd)
    tools = [m for m in step2 if m["role"] == "tool"]
    assert [t["tool_call_id"] for t in tools] == ["call_A", "call_B"]
    assert "streamed" in tools[0]["content"] and "streamed" in tools[1]["content"]
    assert beats == ["Working on it.", "All done."]
    assert out.error is None


def test_tool_fragments_without_index_key_by_id():
    slots, order = {}, []
    agent_loop._merge_tool_delta(slots, order, {"id": "x1", "function": {"name": "bash", "arguments": '{"comm'}})
    agent_loop._merge_tool_delta(slots, order, {"function": {"arguments": 'and":"ls"}'}})
    agent_loop._merge_tool_delta(slots, order, {"id": "x2", "function": {"name": "read_file", "arguments": "{}"}})
    agent_loop._merge_tool_delta(slots, order, {"id": "x2", "function": {"name": "read_file"}})
    calls = [slots[i] for i in sorted(order)]
    assert [(c["id"], c["function"]["name"]) for c in calls] == [("x1", "bash"), ("x2", "read_file")]
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "ls"}


# --- 3. fallback to blocking -------------------------------------------------------

def test_real_mid_stream_disconnect_falls_back_to_blocking(armed, sse_server):
    def script(h, body):
        if body.get("stream"):
            _sse_head(h)
            for f in _text_frames(["Half an ans", "wer.\n\nAnd mo"], finish=None, done=False):
                h.wfile.write(f)
            h.wfile.flush()
            return  # HTTP/1.0: returning closes the socket mid-stream
        payload = json.dumps(_resp(content="The whole answer.")).encode()
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)

    srv = sse_server(script)
    out = _run(armed)  # no on_partial: the aborted text would be HELD
    assert [b.get("stream") for b in srv.bodies] == [True, None]
    # The blocking re-run's payload is the pre-streaming payload verbatim.
    assert "stream" not in srv.bodies[1]
    # The stream asked for its usage chunk (unpriced otherwise);
    # a blocking body returns usage on its own and never carries the field.
    assert srv.bodies[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in srv.bodies[1]
    assert {k: v for k, v in srv.bodies[0].items()
            if k not in ("stream", "stream_options")} == srv.bodies[1]
    # The aborted stream's text was rolled back: no duplicate, no fragment.
    assert out.final_text == "The whole answer."
    assert out.error is None


@pytest.mark.parametrize("bad", ["disconnect", "malformed", "in_stream_error",
                                 "setup_error", "no_terminator"])
def test_stream_failures_fall_back_for_that_step(armed, monkeypatch, bad):
    frames = _text_frames(["Partial ", "text.\n\nmore"])
    resp = {
        "disconnect": _FakeResp(frames, boom_after=3),
        "malformed": _FakeResp([frames[0], b"data: {not json\n\n"] + frames[1:]),
        "in_stream_error": _FakeResp([frames[0],
                                      b'data: {"error": {"message": "overloaded"}}\n\n']),
        "setup_error": OSError("connection refused"),
        "no_terminator": _FakeResp(_text_frames(["cut ", "off"], finish=None, done=False)),
    }[bad]
    streams = _Streams([resp, _FakeResp(_text_frames(["Step two ok."]))])
    monkeypatch.setattr(agent_loop, "_open_stream", streams)
    blocking = _Blocking([_resp(tool_calls=[{
        "id": "c1", "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"command": "true"})}}])])
    _install_blocking(monkeypatch, blocking)

    out = _run(armed)
    assert len(blocking.payloads) == 1          # step 1 re-ran blocking
    assert len(streams.payloads) == 2           # step 2 streamed again
    assert "stream" not in blocking.payloads[0]
    assert "Partial" not in out.final_text and "cut" not in out.final_text
    assert out.final_text == "Step two ok."
    assert out.error is None


def test_blocking_error_after_fallback_is_classified_as_before(armed, monkeypatch):
    import urllib.error
    monkeypatch.setattr(agent_loop, "_open_stream",
                        _Streams([OSError("refused")]))

    def boom(spec, key, payload, timeout_sec):
        raise urllib.error.URLError("down")

    _install_blocking(monkeypatch, boom)
    out = _run(armed)
    assert out.error and "run failed" in out.error


# --- 4. kill switch + substituted transport ---------------------------------------

def test_kill_switch_forces_blocking(armed, monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    assert os.environ["ECHO_EXTERNAL_STREAM"] == "0"  # sentinel, not != ""

    opened = []  # recorded, not raised: the fallback would swallow a raise

    def never(*a, **k):
        opened.append(a)
        raise AssertionError("SSE opened with ECHO_EXTERNAL_STREAM=0")

    monkeypatch.setattr(agent_loop, "_open_stream", never)
    blocking = _Blocking([_resp(content="Blocking reply.")])
    _install_blocking(monkeypatch, blocking)
    beats = []
    out = _run(armed, beats.append)
    assert len(blocking.payloads) == 1 and "stream" not in blocking.payloads[0]
    assert opened == []
    assert beats == ["Blocking reply."]
    assert out.final_text == "" and out.error is None  # streamed as a beat


@pytest.mark.parametrize("val,expect", [("0", False), ("off", False),
                                        ("false", False), ("1", True),
                                        (None, True)])
def test_stream_flag_values(monkeypatch, val, expect):
    if val is None:
        monkeypatch.delenv("ECHO_EXTERNAL_STREAM", raising=False)
    else:
        monkeypatch.setenv("ECHO_EXTERNAL_STREAM", val)
    assert agent_loop._stream_enabled() is expect


def test_substituted_post_chat_is_never_bypassed(armed, monkeypatch):
    opened = []  # recorded, not raised: the fallback would swallow a raise

    def never(*a, **k):
        opened.append(a)
        raise AssertionError("SSE bypassed a substituted transport")

    monkeypatch.setattr(agent_loop, "_open_stream", never)
    blocking = _Blocking([_resp(content="from the fake")])
    monkeypatch.setattr(agent_loop, "_post_chat", blocking)  # stock left alone
    out = _run(armed)
    assert opened == []
    assert out.final_text == "from the fake"


# --- 5. payload compatibility --------------------------------------------------------

def test_streamed_payload_is_blocking_payload_plus_stream(armed, monkeypatch):
    streams = _Streams([_FakeResp(_text_frames(["ok"]))])
    monkeypatch.setattr(agent_loop, "_open_stream", streams)
    _run(armed)
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    blocking = _Blocking([_resp(content="ok")])
    _install_blocking(monkeypatch, blocking)
    _run(armed)
    s, b = streams.payloads[0], blocking.payloads[0]
    assert s.pop("stream") is True
    # ...plus the usage request: OpenAI sends no usage on a
    # stream unless asked, which left every streamed step unpriced.
    assert s.pop("stream_options") == {"include_usage": True}
    assert s == b
    from neo.core import providers
    mt = providers.adapter_for("gpt-5.4")["max_tokens_param"]
    assert b[mt] == 4096


def test_step_budget_marker_unchanged_when_streaming(armed, monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_MAX_STEPS", "2")
    tool_frames = [
        _frame({"tool_calls": [{"index": 0, "id": f"c{i}", "type": "function",
                                "function": {"name": "bash",
                                             "arguments": '{"command":"true"}'}}]})
        for i in range(1)
    ] + [_frame(finish="tool_calls"), b"data: [DONE]\n\n"]
    monkeypatch.setattr(agent_loop, "_open_stream",
                        _Streams([_FakeResp(tool_frames), _FakeResp(tool_frames)]))
    out = _run(armed)
    assert out.final_text == "[stopped: NEO_EXTERNAL_MAX_STEPS=2 step cap reached]"
