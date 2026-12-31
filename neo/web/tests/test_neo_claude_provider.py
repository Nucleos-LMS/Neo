"""Claude as a PEER model in Neo's own loop (Goal 2 step 5, first slice).

Pins the contract of the ``anthropic`` provider row in neo/core/providers.py:

1. ROUTING: ``neo/claude-*`` ids route to the new row (and to the EXTERNAL
   backend in engine.decide); every plain ``claude-*`` id still returns None
   from provider_for — i.e. the Claude SDK path, unchanged.
2. NO HARNESS OPTION: no ``neo/claude-*`` row is ever OFFERED (owner:
   there is no harness to pick — the standard Claude rows are
   Neo-loop models now), and the old gate (``neo_claude_enabled`` /
   ``ECHO_NEO_CLAUDE``) is gone. A previously pinned id still routes.
3. TRANSPORT: a real loopback OpenAI-compatible server stands in for
   api.anthropic.com and a full tool-calling round trip runs through
   agent_loop.run_external_turn — streamed tool_call fragments, the tool
   really executes, its result goes back under the matching tool_call_id,
   the prefix is stripped before the wire, the key travels as Bearer, and
   the token cap uses max_completion_tokens.
4. PRICING: a neo/claude-* id prices as the same model (same API bill).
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

from neo.core import agent_loop, engine, model_prices  # noqa: E402
from neo.core import providers  # noqa: E402


# --- 1. routing -----------------------------------------------------------------

@pytest.mark.parametrize("mid", [
    "neo/claude-opus-5-5", "neo/claude-sonnet-5-5", "neo/claude-haiku-5-5",
    "NEO/Claude-Opus-5-5",
])
def test_neo_claude_routes_to_anthropic_row(mid):
    assert providers.provider_for(mid) == "anthropic"
    assert providers.is_external(mid)
    d = engine.decide(mid)
    assert d.backend == engine.EXTERNAL and d.provider == "anthropic"


@pytest.mark.parametrize("mid", [
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5-20251001",
    "claude-fable-5-1", "opus", "sonnet", "",
])
def test_plain_claude_runs_in_neos_loop_on_optin(mid, monkeypatch):
    """The rollback: a plain Claude id routes to Neo's loop as
    neo/<id> ONLY when the thread opts in (runtime="neo"); unpinned it runs
    on the SDK harness. provider_for itself stays None for plain ids — the
    rewrite is decide()'s job, so picker/provider mappings don't move."""
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)
    monkeypatch.setenv("NEO_MODEL", "claude-test-default")
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")
    assert providers.provider_for(mid) is None
    d = engine.decide(mid, runtime=engine.RUNTIME_NEO)
    assert d.backend == engine.EXTERNAL
    assert d.provider == "anthropic"
    assert d.model == providers.NEO_CLAUDE_PREFIX + (mid or "claude-test-default")
    # Unpinned, the same id stays on the Claude Code harness (the default).
    assert engine.decide(mid).backend == engine.SDK
    # Break-glass forces the SDK even on a neo-pinned thread.
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
    assert engine.decide(mid, runtime=engine.RUNTIME_NEO).backend == engine.SDK


def test_prefix_is_stripped_before_the_api_sees_it():
    assert providers._strip_model_prefix("neo/claude-opus-5-5") == "claude-opus-5-5"
    assert providers._strip_model_prefix("claude-opus-5-5") == "claude-opus-5-5"


def test_no_dual_claude_rows_in_the_catalog():
    """The anthropic catalogue is EMPTY on purpose: the standard Claude rows
    run in Neo's loop, so a second '(Neo loop)' row would be a harness
    option — the thing the owner killed. Routing for old pins stays."""
    assert providers.MODEL_CATALOG["anthropic"] == ()
    assert providers.provider_for("neo/claude-opus-5-5") == "anthropic"


def test_anthropic_spec_shape():
    spec = providers.PROVIDERS["anthropic"]
    assert spec["base"] == "https://api.anthropic.com/v1"
    assert spec["key_resolver"] == "intelligence"
    # The wire quirk is an ADAPTER (format-only table), not a provider field.
    assert "max_tokens_param" not in spec
    assert providers.adapter_for("neo/claude-opus-5-5")["max_tokens_param"] == "max_completion_tokens"


def test_key_resolves_through_the_shared_lookup(monkeypatch, tmp_path):
    """The anthropic row has NO key of its own: credential() is the router's
    Decision, and the org key it carries comes from the router's own lookup
    (service env, then the card file)."""
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "_service_root", lambda: tmp_path)
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _store(monkeypatch, tmp_path)
    job = {"system_job": "service_helper"}
    assert providers._api_key("anthropic") == ""          # never a raw key
    assert not providers.usable(providers.credential("anthropic", **job))
    (tmp_path / "anthropic_api_key.json").write_text(json.dumps({"api_key": "sk-ant-api03-card"}))
    d = providers.credential("anthropic", **job)
    assert isinstance(d, _so.Decision) and d.authorized
    assert d.messages_headers()["x-api-key"] == "sk-ant-api03-card"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-env")
    assert providers.credential("anthropic", **job).messages_headers()["x-api-key"] == "sk-ant-api03-env"
    with pytest.raises(TypeError):                         # no key string reaches Anthropic
        providers.auth_headers(providers.PROVIDERS["anthropic"], "sk-ant-api03-env")


def _store(monkeypatch, tmp_path, who="alex@example.com"):
    from neo.core import storage
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    st = storage.Store(tmp_path / "state.db")
    st.upsert_user(who)
    monkeypatch.setattr(storage, "open_default_store", lambda: st)
    return st


def test_oauth_token_in_env_is_not_an_api_key(monkeypatch, tmp_path):
    """An sk-ant-oat value is a Claude Code OAuth token; sent as an API key
    it 401s every turn. The canonical resolver treats it as absent, and the
    row must inherit that (it delegates instead of reading the var)."""
    from neo.core import intelligence
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "_service_root", lambda: tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-xyz")
    _store(monkeypatch, tmp_path)
    assert providers._api_key("anthropic") == ""
    assert providers.has_key("anthropic") is False
    d = providers.credential("anthropic", system_job="service_helper")
    assert not d.authorized and d.reason == "no_org_key"


# --- 2. no harness option left ---------------------------------------------------

def _ids(rows):
    return {r["id"] for r in rows}


@pytest.mark.parametrize("val", [None, "0", "1", "true"])
def test_no_neo_row_is_ever_offered(monkeypatch, val):
    """Key present, legacy flag in every historical state: no neo/ row.
    Offering one would reopen the harness choice the owner closed."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    if val is None:
        monkeypatch.delenv("ECHO_NEO_CLAUDE", raising=False)
    else:
        monkeypatch.setenv("ECHO_NEO_CLAUDE", val)
    got = _ids(providers.selectable_models("alex@example.com"))
    assert not any(i.startswith("neo/") for i in got)


def test_the_gate_and_its_org_key_are_gone():
    """neo_claude_enabled was an OPTION (an org setting choosing the harness);
    the kill removes it outright rather than defaulting it."""
    assert not hasattr(providers, "neo_claude_enabled")
    assert not hasattr(providers, "_neo_claude_env_enabled")
    from neo.core import org_config
    assert "neo_claude_enabled" not in org_config.REGISTRY
    assert providers._GATED_PROVIDERS == {}


# --- 3. a tool-calling round trip against a fake server --------------------------

def _frame(delta=None, finish=None):
    choice = {"index": 0, "delta": delta or {}}
    if finish:
        choice["finish_reason"] = finish
    return b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"


class _FakeAnthropic:
    """Loopback stand-in for api.anthropic.com's OpenAI-compatible endpoint.
    Records (path, headers, body) of every request; scripted by step."""

    def __init__(self):
        outer = self
        self.requests = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append((self.path, dict(self.headers), body))
                step = len(outer.requests)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if step == 1:
                    # Exactly the fragment shape the live endpoint streamed in
                    # the probe: id+name first, arguments in slices.
                    frames = [
                        _frame({"role": "assistant"}),
                        _frame({"tool_calls": [{"index": 0, "id": "toolu_01ABC",
                                "type": "function",
                                "function": {"name": "bash", "arguments": ""}}]}),
                        _frame({"tool_calls": [{"index": 0, "type": "function",
                                "function": {"arguments": "{\"comma"}}]}),
                        _frame({"tool_calls": [{"index": 0, "type": "function",
                                "function": {"arguments": "nd\": \"echo neo-claude-ok\"}"}}]}),
                        _frame(finish="tool_calls"),
                    ]
                else:
                    frames = [_frame({"content": "Ran it: neo-claude-ok."}),
                              _frame(finish="stop")]
                for f in frames:
                    self.wfile.write(f)
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def fake_anthropic(monkeypatch):
    srv = _FakeAnthropic()
    monkeypatch.setitem(providers.PROVIDERS["anthropic"], "base", srv.url)
    from neo.core import providers as stub_providers  # the module the loop imports
    if stub_providers.PROVIDERS is not providers.PROVIDERS:
        monkeypatch.setitem(stub_providers.PROVIDERS["anthropic"], "base", srv.url)
    yield srv
    srv.close()


def test_tool_round_trip_through_the_loop(fake_anthropic, monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.delenv("ECHO_EXTERNAL_STREAM", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")  # real _api_key path
    # _api_key asks THE router for this user; the store answers "no seat"
    # (a ready seat cannot ride the Messages API either way).
    from neo.core import spawn_options as so

    class _NoSeat:
        def get_user(self, email):  # the router checks the requester is a user (4158 r3)
            return {"email": email}

        def get_user_settings(self, who):
            return {}

        def get_seat_token(self, who):
            return None

        def seat_status(self, who):
            return {}
    monkeypatch.setattr(so, "_base_store", lambda store: _NoSeat())
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    # This pins the OpenAI-COMPAT wire format, still the kill-switch path.
    # The default (native /v1/messages + prompt caching) is pinned
    # in test_anthropic_native_loop.py.
    monkeypatch.setenv("ECHO_NEO_ANTHROPIC_NATIVE", "0")

    out = agent_loop.run_external_turn(
        model="neo/claude-sonnet-5-5", system_prompt="BASE",
        context_prompt="run the echo", workspace=tmp_path,
        user="alex@example.com", store=object(),
    )

    assert out.error is None, out.error
    assert out.final_text == "Ran it: neo-claude-ok."
    reqs = fake_anthropic.requests
    assert len(reqs) == 2
    for path, headers, body in reqs:
        assert path == "/v1/chat/completions"
        # The router's Decision supplies the auth (org key: x-api-key).
        assert headers.get("X-Api-Key", headers.get("x-api-key")) == "sk-ant-test"
        assert "Authorization" not in headers
        assert body["model"] == "claude-sonnet-5-5"  # prefix never on the wire
        assert body["stream"] is True
        assert "max_completion_tokens" in body and "max_tokens" not in body
        assert "tool_choice" not in body  # 5.5 models 400 on forced choice
        assert body["tools"]
    # Step 2 carries the assistant tool_calls and the REAL tool output back
    # under the id the model minted.
    msgs = reqs[1][2]["messages"]
    asst = [m for m in msgs if m["role"] == "assistant"][-1]
    assert asst["tool_calls"][0]["id"] == "toolu_01ABC"
    assert json.loads(asst["tool_calls"][0]["function"]["arguments"]) == {
        "command": "echo neo-claude-ok"}
    tool = [m for m in msgs if m["role"] == "tool"][-1]
    assert tool["tool_call_id"] == "toolu_01ABC"
    assert "neo-claude-ok" in tool["content"]


def test_no_key_is_an_honest_error_not_an_sdk_fallthrough(monkeypatch, tmp_path):
    from neo.core import spawn_options as _so
    monkeypatch.setattr(_so, "_service_root", lambda: tmp_path)
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    st = _store(monkeypatch, tmp_path)
    out = agent_loop.run_external_turn(
        model="neo/claude-opus-5-5", system_prompt="BASE", context_prompt="x",
        workspace=tmp_path, user="alex@example.com", store=st,
    )
    # The router refused (member, no seat, no org key): an honest error
    # naming why, and no request sent.
    assert out.error and "no_org_key" in out.error and not out.final_text


# --- 4. pricing ----------------------------------------------------------------

def test_neo_claude_prices_as_the_same_model():
    for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
        assert model_prices.rate_for("neo/" + m) == model_prices.rate_for(m)
        assert model_prices.rate_for("neo/" + m) is not None
