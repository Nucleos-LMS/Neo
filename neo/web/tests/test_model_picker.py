"""The multi-model seam: which models are OFFERED, and what a turn on one does.

neo/core/providers.py was a complete OpenAI/Groq/Gemini backend with ZERO
importers — nothing listed its models anywhere a person could pick one, and
nothing routed a turn to it. Both halves are wired now, and the two bugs that
only a real request could find are pinned here:

  * GPT-5-era models REJECT ``max_tokens`` (400 unsupported_parameter);
  * an OpenAI stream delivers TOKENS, while TurnAccumulator posts one chat
    message per ``add_text`` call, so raw deltas meant 89 messages for one
    two-paragraph answer.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import providers  # noqa: E402


@pytest.fixture
def creds(tmp_path, monkeypatch):
    """An isolated credentials dir with every provider env var cleared."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    for spec in providers.PROVIDERS.values():
        monkeypatch.delenv(spec["key"], raising=False)
    monkeypatch.setattr(providers, "_registry_key_path", lambda p, u=None: None)
    return tmp_path


# --- which models get offered -------------------------------------------------

def test_a_provider_with_no_key_offers_nothing(creds):
    """An offered model with no key behind it is a picker entry whose every
    turn fails — absent beats present-and-broken."""
    assert providers.selectable_models() == []


def test_connecting_a_provider_puts_its_models_in_the_picker(creds):
    (creds / "openai_api_key.json").write_text(json.dumps({"api_key": "sk-test"}))
    ids = [m["id"] for m in providers.selectable_models()]
    assert ids == [m["id"] for m in providers.MODEL_CATALOG["openai"]]
    assert all(m["label"] and m["sub"] for m in providers.selectable_models())


def test_every_catalogued_id_routes_back_to_its_own_provider():
    """A typo'd id is the failure this catches: provider_for matches on
    PREFIXES, so an id in the wrong row (or in no row) would be offered and
    then refuse to run."""
    for provider, rows in providers.MODEL_CATALOG.items():
        for row in rows:
            assert providers.provider_for(row["id"]) == provider, row
            assert providers.is_external(row["id"]), row


def test_a_broken_keyfile_hides_a_row_instead_of_500ing_the_picker(creds, monkeypatch):
    monkeypatch.setattr(providers, "has_key",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert providers.selectable_models() == []


# --- what a turn on one actually sends ----------------------------------------

class _FakeResponse:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(self._lines)


def _sse(*contents):
    out = [b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n']
    for c in contents:
        out.append(b"data: " + json.dumps({"choices": [{"delta": {"content": c}}]}).encode() + b"\n")
    out.append(b"data: [DONE]\n")
    return out


@pytest.fixture
def capture(monkeypatch):
    """Run a turn without a network, keeping the request that would go out."""
    sent = {}

    def _fake_urlopen(req, timeout=None):
        sent["url"] = req.full_url
        sent["payload"] = json.loads(req.data.decode())
        return _FakeResponse(sent.pop("_stream", _sse("hello")))

    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    monkeypatch.setattr(providers.urllib.request, "urlopen", _fake_urlopen)
    return sent


def test_openai_gets_max_completion_tokens_not_max_tokens(capture):
    """The live API's own words: "Unsupported parameter: 'max_tokens' is not
    supported with this model. Use 'max_completion_tokens' instead." Every
    GPT turn 400'd on this before the parameter name became provider data."""
    r = providers.run_external(model="gpt-5.4-mini", system_prompt="s", context_prompt="c")
    assert r.error is None
    assert "max_completion_tokens" in capture["payload"]
    assert "max_tokens" not in capture["payload"]


def test_a_provider_that_wants_the_old_name_still_gets_it(capture, monkeypatch):
    monkeypatch.setitem(providers.PROVIDERS["groq"], "base", "https://api.groq.com/openai/v1")
    providers.run_external(model="groq/llama-3.3-70b", system_prompt="s", context_prompt="c")
    assert "max_tokens" in capture["payload"]
    assert "max_completion_tokens" not in capture["payload"]


def test_partials_are_paragraphs_not_tokens(capture, monkeypatch):
    """TurnAccumulator posts one chat message per add_text call. An OpenAI
    stream arrives a token at a time, so feeding deltas straight in posted 89
    messages for one two-paragraph answer (measured)."""
    capture["_stream"] = _sse("Promotion", " gates", " exist.", "\n\n", "They", " refuse.")
    seen = []
    r = providers.run_external(model="gpt-5.4-mini", system_prompt="s", context_prompt="c",
                               on_partial=seen.append)
    assert r.error is None
    assert seen == ["Promotion gates exist.", "They refuse."]


def test_without_a_partial_consumer_the_whole_answer_comes_back(capture):
    capture["_stream"] = _sse("one", "\n\n", "two")
    r = providers.run_external(model="gpt-5.4-mini", system_prompt="s", context_prompt="c")
    assert r.final_text == "one\n\ntwo"


def test_the_requesters_own_key_is_the_one_used(monkeypatch):
    """Dropping ``user`` here silently demotes every BYOK user to the org key:
    it works for whoever set that one up and fails for everyone else."""
    asked = {}

    def _record(provider, user=None):
        asked["user"] = user
        return ""          # no key -> the early return, so no request is made

    monkeypatch.setattr(providers, "_api_key", _record)
    r = providers.run_external(model="gpt-5.4", system_prompt="s", context_prompt="c",
                               user="alex@example.com")
    assert asked["user"] == "alex@example.com"
    assert "isn't connected" in (r.error or ""), "no key is a message, not a crash"


# --- openrouter: the fourth OpenAI-compatible provider (E4.2) -------------------

def test_openrouter_provider_entry_shape():
    """The entry follows the exact convention of the other three — same key
    fields, so the connections flow and the SECRET_CARD path both work the
    day a record/key exists, with no second code change."""
    spec = providers.PROVIDERS["openrouter"]
    assert spec["base"] == "https://openrouter.ai/api/v1"
    assert spec["key"] == "OPENROUTER_API_KEY"
    assert spec["keyfile"] == "openrouter"
    assert spec["slug"] == "openrouter"
    assert spec["card_keyfile"] == "openrouter_api_key.json"
    # The catalogue carries only ids somebody ran live (the
    # scorecard): the free Nemotron row earned its place there. Every row
    # must keep the picker's shape and route back to openrouter, or the
    # picker would offer an id run_external can't dispatch.
    rows = providers.MODEL_CATALOG["openrouter"]
    ids = [r["id"] for r in rows]
    assert "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free" in ids
    for r in rows:
        assert r.keys() >= {"id", "label", "sub"}
        assert providers.provider_for(r["id"]) == "openrouter"


def test_openrouter_ids_route_to_openrouter_not_groq():
    """OpenRouter ids embed OTHER vendors' names after the prefix —
    "openrouter/meta-llama/…" contains "llama", which groq's rule matches —
    so the prefix check must win first."""
    assert providers.provider_for(
        "openrouter/meta-llama/llama-3.3-70b-instruct") == "openrouter"
    assert providers.provider_for("openrouter/openai/gpt-4o") == "openrouter"
    assert providers.is_external("openrouter/x-ai/grok-4")
    # …and the prefix is stripped before the API sees the id (OpenRouter's
    # own ids are already "vendor/model").
    assert providers._strip_model_prefix(
        "openrouter/meta-llama/llama-3.3-70b-instruct"
    ) == "meta-llama/llama-3.3-70b-instruct"


def test_openrouter_routes_through_engine_decide():
    """A pinned openrouter id must take the EXTERNAL path, never the Claude
    SDK/CLI (which would reject it on its first turn)."""
    from neo.core import engine

    d = engine.decide("openrouter/qwen/qwen3-coder", backend="sdk")
    assert d.backend == engine.EXTERNAL
    assert d.provider == "openrouter"


def test_openrouter_key_resolution_env_then_card(creds, monkeypatch):
    """Sentinel-based on purpose: the turn env inside Neo carries EMPTY
    provider keys, so asserting against != '' proves nothing."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-sentinel")
    assert providers._api_key("openrouter") == "sk-or-env-sentinel"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert providers.has_key("openrouter") is False  # nothing on disk yet
    (creds / "openrouter_api_key.json").write_text(
        json.dumps({"api_key": "sk-or-card-sentinel"}))
    assert providers._api_key("openrouter") == "sk-or-card-sentinel"


def test_openrouter_turn_posts_to_openrouter(capture):
    r = providers.run_external(
        model="openrouter/meta-llama/llama-3.3-70b-instruct",
        system_prompt="s", context_prompt="c")
    assert r.error is None
    assert capture["url"].startswith("https://openrouter.ai/api/v1/")
    assert capture["payload"]["model"] == "meta-llama/llama-3.3-70b-instruct"
    assert "max_tokens" in capture["payload"]  # default param name, like groq


# --- and that a pinned external model actually goes there ----------------------

def test_the_runner_sends_an_external_model_to_its_provider(monkeypatch):
    from neo.core import runner

    seen = {}
    monkeypatch.setattr(providers, "run_external",
                        lambda **kw: seen.update(kw) or runner.RunResult())
    monkeypatch.setattr(runner, "_run_via_sdk",
                        lambda **kw: pytest.fail("a GPT turn must not reach the Claude SDK"))

    runner._run_dispatch(
        prompt="the turn", workspace="/tmp", session_uuid=None, resume=False,
        claude_bin=None, timeout_sec=120, on_tool_call=None, on_text_chunk=None,
        on_partial=None, partial_retain=False, extra_flags=[], store=None,
        thread_ts=None, task_number=None, backend="sdk", model="gpt-5.4",
        requester="alex@example.com")

    assert seen["model"] == "gpt-5.4"
    assert seen["context_prompt"] == "the turn"
    assert seen["user"] == "alex@example.com", "BYOK: the turn runs on the requester's key"


def test_a_neo_pinned_claude_turn_runs_through_the_external_path(monkeypatch):
    """A neo-pinned thread (rollback: Neo is the opt-in) hands a
    Claude turn to agent_loop with the decision's REWRITTEN id, not the raw
    arg."""
    from neo.core import agent_loop, runner

    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    seen: dict = {}
    marker = runner.RunResult()

    def fake_turn(**kw):
        seen.update(kw)
        return marker

    class _St:
        def get_task(self, n):
            return {"task_number": n, "runtime": "neo"}

    monkeypatch.setattr(agent_loop, "run_external_turn", fake_turn)
    monkeypatch.setattr(runner, "_run_via_sdk",
                        lambda **kw: pytest.fail("a neo-pinned thread must not pick the SDK"))

    out = runner._run_dispatch(
        prompt="p", workspace="/tmp", session_uuid=None, resume=False, claude_bin=None,
        timeout_sec=1, on_tool_call=None, on_text_chunk=None, on_partial=None,
        partial_retain=False, extra_flags=[], store=_St(), thread_ts=None,
        task_number=9, backend="sdk", model="claude-opus-5", requester=None)
    assert out is marker
    assert seen["model"] == "neo/claude-opus-5"


def test_break_glass_keeps_a_claude_model_on_the_sdk(monkeypatch):
    from neo.core import runner

    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
    monkeypatch.setattr(providers, "run_external",
                        lambda **kw: pytest.fail("Claude must not go through providers"))
    marker = runner.RunResult()
    monkeypatch.setattr(runner, "_run_via_sdk", lambda **kw: marker)

    out = runner._run_dispatch(
        prompt="p", workspace="/tmp", session_uuid=None, resume=False, claude_bin=None,
        timeout_sec=1, on_tool_call=None, on_text_chunk=None, on_partial=None,
        partial_retain=False, extra_flags=[], store=None, thread_ts=None,
        task_number=None, backend="sdk", model="claude-opus-5", requester=None)
    assert out is marker
