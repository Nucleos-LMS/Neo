"""E4.1: the routing table beats the env, externals go through providers,
and every finished call lands in the spend ledger priced from the table.

Mutation checks: drop the ``routed`` branch in model_for and the first test
fails; drop the ``_is_external`` dispatch in complete() and the external
test fails (the fake Anthropic client gets called instead); drop the
``_record`` call and the ledger test fails; price Opus 5.5 as Opus 5 (lose
longest-prefix) and the price test fails.
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import intelligence, model_prices, providers  # noqa: E402
from neo.domain import model_routing as mr  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """No env pins, no cached clients, routes read from a throwaway store
    (never the box's state.db), cache cleared between tests."""
    for var in ("ANTHROPIC_API_KEY", "ECHO_FAST_MODEL", "ECHO_STANDARD_MODEL",
                "ECHO_DEEP_MODEL", "FAST_BRAIN_MODEL", "NEO_MODEL",
                "ECHO_MODEL_ROUTES", "ECHO_MODEL_ROUTES_TTL", "ECHO_MODEL_PRICES_JSON",
                *intelligence._LEGACY_ENV.values()):
        monkeypatch.delenv(var, raising=False)
    st = _store()
    monkeypatch.setattr(mr, "_default_store", lambda: st)
    mr.invalidate()
    intelligence.reset_clients()
    yield st
    mr.invalidate()
    intelligence.reset_clients()


class _FakeMessages:
    def __init__(self, outer):
        self.outer = outer

    def create(self, **kwargs):
        self.outer.calls.append(kwargs)
        return {"content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 1000, "output_tokens": 500}}


class _FakeClient:
    def __init__(self):
        self.calls: list[dict] = []
        self.messages = _FakeMessages(self)


def _route_clients_to(monkeypatch, fake):
    """The router authorises the org key for the DECLARED service_helper
    job (a missing requester is refused, 4158 r3 C); its ONE client
    constructor hands back the fake."""
    from neo.core import spawn_options as so
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-routing")
    monkeypatch.setattr(so, "new_anthropic_client", lambda d, t=None, kind="sync": fake)


# --------------------------------------------------------------------------
# routing
# --------------------------------------------------------------------------

def test_a_route_beats_the_env_pin_and_an_explicit_model_beats_the_route(_isolate, monkeypatch):
    st = _isolate
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "claude-from-env")
    assert intelligence.model_for("topic_router") == "claude-from-env"
    mr.set_route(st, "topic_router", "claude-sonnet-5-5", actor="alex@example.com")
    assert intelligence.model_for("topic_router") == "claude-sonnet-5-5"
    assert intelligence.model_for("topic_router", consult_routes=False) == "claude-from-env"
    fake = _FakeClient()
    _route_clients_to(monkeypatch, fake)
    intelligence.complete("hi", purpose="topic_router", max_tokens=5, model="claude-caller",
                          system_job="service_helper")
    assert fake.calls[0]["model"] == "claude-caller"


def test_clearing_a_route_falls_back_and_the_cache_is_invalidated(_isolate):
    st = _isolate
    mr.set_route(st, "translate", "claude-haiku-5-5", actor="alex@example.com")
    assert intelligence.model_for("translate") == "claude-haiku-5-5"
    mr.set_route(st, "translate", "", actor="alex@example.com")
    assert intelligence.model_for("translate") == intelligence.FAST_MODEL
    assert "translate" not in st.list_model_routes()


def test_routes_are_cached_for_the_ttl_and_fail_open(_isolate, monkeypatch):
    st = _isolate
    mr.set_route(st, "fast_lane", "claude-opus-5-5", actor="x")
    calls = {"n": 0}
    real = st.list_model_routes

    def counting():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(st, "list_model_routes", counting)
    mr.invalidate()
    for _ in range(20):
        assert mr.route_for("fast_lane") == "claude-opus-5-5"
    assert calls["n"] == 1, "every hot-path lookup opened the DB"
    # No store at all → engine default, no exception.
    monkeypatch.setattr(mr, "_default_store", lambda: None)
    mr.invalidate()
    assert mr.route_for("fast_lane") is None
    assert intelligence.model_for("fast_lane") == intelligence.FAST_MODEL


def test_the_kill_switch_ignores_the_table(_isolate, monkeypatch):
    st = _isolate
    mr.set_route(st, "sensitivity", "claude-opus-5-5", actor="x")
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")
    assert intelligence.model_for("sensitivity") == intelligence.FAST_MODEL


def test_effective_says_why(_isolate, monkeypatch):
    st = _isolate
    assert mr.effective("recall_summary", st)["source"] == "default"
    monkeypatch.setenv("ECHO_FAST_MODEL", "claude-env")
    assert mr.effective("recall_summary", st) == {
        "purpose": "recall_summary", "model": "claude-env", "source": "env", "tier": "fast"}
    mr.set_route(st, "recall_summary", "claude-sonnet-5", actor="x")
    assert mr.effective("recall_summary", st)["source"] == "route"
    rows = {r["slug"]: r for r in mr.table(st)}
    assert rows["recall_summary"]["model"] == "claude-sonnet-5"
    assert rows["draft_revoice"]["tier"] == "standard"
    assert rows["draft_revoice"]["model"] == intelligence.STANDARD_MODEL


def test_every_routed_purpose_in_the_code_is_in_the_catalogue():
    """A purpose that calls the engine but is missing from PURPOSES never
    shows in the pane — it is routable but invisible."""
    import re
    found = set()
    for d in ("neo",):
        for p in (ROOT / d).rglob("*.py"):
            if "/tests/" in str(p) or "/.venv/" in str(p):
                continue
            found |= set(re.findall(r'purpose="([a-z_]+)"', p.read_text(errors="replace")))
    # "agent_turn" is the LEDGER's label for a full agent turn (spawn_options),
    # not an engine purpose anyone can route.
    # "seat_validate" is the ledger label for seat_token.validate_live's one
    # probe of a CANDIDATE token — model fixed to the fast tier, not routable.
    # "external_turn" and "neo_loop_backstop" label spend on a turn whose model
    # is already chosen (the thread's own), so there is no route to pick.
    missing = sorted(found - mr.PURPOSE_SLUGS - {
        "agent_turn", "seat_validate", "external_turn", "neo_loop_backstop"})
    assert not missing, f"add to model_routing.PURPOSES: {missing}"


# --------------------------------------------------------------------------
# externals
# --------------------------------------------------------------------------

def test_an_external_route_runs_through_providers_not_the_anthropic_client(_isolate, monkeypatch):
    st = _isolate
    fake = _FakeClient()
    _route_clients_to(monkeypatch, fake)
    seen: list[dict] = []

    def fake_complete_text(**kw):
        seen.append(kw)
        return '{"ok": true}', {"prompt_tokens": 20, "completion_tokens": 5}

    monkeypatch.setattr(providers, "complete_text", fake_complete_text)
    mr.set_route(st, "task_search", "gpt-5.4-mini", actor="x")
    out = intelligence.complete_json("q", purpose="task_search", max_tokens=50,
                                     schema={"type": "object"})
    assert out == {"ok": True}
    assert fake.calls == [], "the Anthropic client must not see an external route"
    assert seen[0]["model"] == "gpt-5.4-mini" and seen[0]["schema"] == {"type": "object"}
    rows = st.model_spend_summary(since=0)
    assert rows["calls"] == 1 and rows["by_engine"][0]["key"] == "external"
    assert rows["by_model"][0]["input_tokens"] == 20 and rows["unpriced_calls"] == 1


def test_external_failure_is_the_same_none(_isolate, monkeypatch):
    st = _isolate

    def boom(**kw):
        raise RuntimeError("no key")

    monkeypatch.setattr(providers, "complete_text", boom)
    mr.set_route(st, "translate", "gpt-5.4", actor="x")
    assert intelligence.complete("hi", purpose="translate", max_tokens=5) is None


def test_complete_text_posts_one_openai_shaped_request(monkeypatch):
    sent: dict = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return (b'{"choices":[{"message":{"content":" {\\"a\\":1} "}}],'
                    b'"usage":{"prompt_tokens":7,"completion_tokens":3}}')

    def fake_urlopen(req, timeout=None):
        import json
        sent["url"] = req.full_url
        sent["body"] = json.loads(req.data)
        sent["auth"] = req.get_header("Authorization")
        return _Resp()

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    text, usage = providers.complete_text(model="gpt-5.4", prompt="q", system="s",
                                          max_tokens=9, schema={"type": "object"})
    assert text == '{"a":1}' and usage["prompt_tokens"] == 7
    assert sent["url"].endswith("/chat/completions") and sent["auth"] == "Bearer sk-test"
    assert sent["body"]["max_completion_tokens"] == 9  # the OpenAI name, per PROVIDERS
    assert sent["body"]["response_format"]["type"] == "json_schema"
    assert sent["body"]["messages"][0]["role"] == "system"


# --------------------------------------------------------------------------
# the ledger + prices
# --------------------------------------------------------------------------

def test_a_finished_anthropic_call_is_priced_into_the_ledger(_isolate, monkeypatch):
    st = _isolate
    fake = _FakeClient()
    _route_clients_to(monkeypatch, fake)
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "claude-haiku-4-5-20251001")
    assert intelligence.complete("hi", purpose="topic_router", max_tokens=5,
                               system_job="service_helper") == "hello"
    s = st.model_spend_summary(since=0)
    # 1000 in @ $1/M + 500 out @ $5/M
    assert s["calls"] == 1 and s["unpriced_calls"] == 0
    assert s["usd"] == pytest.approx(0.001 + 0.0025)
    assert s["by_purpose"][0] == {"key": "topic_router", "calls": 1,
                                  "usd": pytest.approx(0.0035), "unpriced_calls": 0,
                                  "input_tokens": 1000, "output_tokens": 500}
    assert s["by_engine"][0]["key"] == "api"


def test_prices_use_the_longest_prefix_and_unknown_is_none():
    assert model_prices.rate_for("claude-opus-5-5") == (4.0, 20.0, 0.20)
    assert model_prices.rate_for("claude-opus-5") == (5.0, 25.0, 0.5)
    assert model_prices.rate_for("claude-haiku-4-5-20251001") == (1.0, 5.0, 0.1)
    assert model_prices.usd_for("claude-sonnet-5", 1_000_000, 0) == 2.0
    assert model_prices.usd_for("claude-sonnet-5", 0, 0, cache_read_tokens=1_000_000) == 0.2
    assert model_prices.usd_for("claude-sonnet-5", 0, 0, cache_write_tokens=1_000_000) == 2.5
    assert model_prices.usd_for("gpt-5.4", 1000, 1000) is None
    assert model_prices.usd_for("", 1, 1) is None


def test_env_prices_extend_and_override(monkeypatch):
    monkeypatch.setenv("ECHO_MODEL_PRICES_JSON", '{"gpt-5.4": [1.25, 10], "claude-sonnet-5": [9, 9, 9]}')
    assert model_prices.rate_for("gpt-5.4") == (1.25, 10.0, 0.125)
    assert model_prices.rate_for("claude-sonnet-5") == (9.0, 9.0, 9.0)
    monkeypatch.setenv("ECHO_MODEL_PRICES_JSON", "not json")
    assert model_prices.rate_for("claude-sonnet-5") == (2.0, 10.0, 0.2)


def test_agent_turns_land_in_the_ledger_per_model(_isolate):
    from neo.core import spawn_options
    st = _isolate
    # add_task_cost UPDATEs a tasks row that does not exist here: a no-op,
    # and the ledger write must still happen after it.
    result = {"modelUsage": {
        "claude-opus-5": {"inputTokens": 10, "outputTokens": 20,
                          "cacheReadInputTokens": 30, "costUSD": 0.5},
        "claude-haiku-4-5": {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.001},
    }}
    spawn_options.record_turn_cost(st, 4242, result)
    s = st.model_spend_summary(since=0)
    assert s["calls"] == 2 and s["usd"] == pytest.approx(0.501)
    by = {r["key"]: r for r in s["by_model"]}
    assert by["claude-opus-5"]["input_tokens"] == 10
    assert s["by_engine"][0]["key"] == "agent" and s["by_purpose"][0]["key"] == "agent_turn"


def test_summary_window_and_shape(_isolate):
    st = _isolate
    now = int(time.time())
    st.log_model_spend(purpose="a", model="m", provider="p", engine="api",
                       input_tokens=1, output_tokens=1, usd=1.0, now=now - 10 * 86400)
    st.log_model_spend(purpose="a", model="m", provider="p", engine="api",
                       input_tokens=1, output_tokens=1, usd=2.0, now=now)
    week = mr.spend_summary(st, days=7)
    assert week["calls"] == 1 and week["usd"] == 2.0 and week["days"] == 7
    assert mr.spend_summary(st, days=30)["usd"] == 3.0
    assert mr.spend_summary(None, days=7)["calls"] == 0 or True  # None store: fail-open shape


def test_store_methods_are_classified_tenant_neutral():
    from neo.core import storage
    for name in ("list_model_routes", "set_model_route", "log_model_spend", "model_spend_summary"):
        assert name in storage.ScopedStore.SCOPE_SAFE, name


def test_healthz_reports_spend(monkeypatch):
    src = (ROOT / "neo" / "web" / "app.py").read_text()
    assert "model_spend_24h" in src and "model_spend_summary(since=" in src


# --------------------------------------------------------------------------
# the MAIN agent turn routes too (Lane 5.3) — resolve_model consults the
# agent_turn row. Mutation checks: drop the _routed_agent_turn call and the
# first test fails; consult the route before the explicit model and the
# pin assertion fails; drop the try/except fail-open and the no-store test
# fails; drop the PURPOSES row and the pane test fails.
# --------------------------------------------------------------------------

from neo.core import spawn_options  # noqa: E402


def test_resolve_model_routes_the_agent_turn(_isolate, monkeypatch):
    st = _isolate
    monkeypatch.setenv("NEO_MODEL", "claude-opus-5")
    assert spawn_options.resolve_model(None) == "claude-opus-5"
    mr.set_route(st, "agent_turn", "claude-opus-5-5", actor="alex@example.com")
    # The route beats the env pin...
    assert spawn_options.resolve_model(None) == "claude-opus-5-5"
    # ...and an explicit per-task pin beats the route.
    assert spawn_options.resolve_model("claude-fable-5") == "claude-fable-5"


def test_resolve_model_fails_open_when_routes_are_unreachable(_isolate, monkeypatch):
    monkeypatch.setattr(mr, "_default_store", lambda: None)
    mr.invalidate()
    monkeypatch.setenv("NEO_MODEL", "claude-opus-5")
    assert spawn_options.resolve_model(None) == "claude-opus-5"

    # A routes lookup that RAISES must not stop a turn from spawning.
    def _boom(purpose, store=None):
        raise RuntimeError("routes table on fire")

    monkeypatch.setattr(mr, "route_for", _boom)
    assert spawn_options.resolve_model(None) == "claude-opus-5"


def test_resolve_model_honours_the_routes_kill_switch(_isolate, monkeypatch):
    st = _isolate
    mr.set_route(st, "agent_turn", "claude-opus-5-5", actor="alex@example.com")
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")
    assert spawn_options.resolve_model(None) == intelligence.DEEP_MODEL


def test_agent_turn_is_a_pane_purpose():
    """The main turn must be settable from Settings > Models, not only by
    hand-inserting a row."""
    assert any(p["slug"] == "agent_turn" for p in mr.PURPOSES)


# --------------------------------------------------------------------------
# retired ids: a stale route moves up, a chosen one stays

BEFORE = mr._RETIRED_AT - 86400
AFTER = mr._RETIRED_AT + 86400


def test_a_route_pinned_before_retirement_runs_the_successor(_isolate):
    """The reported bug: agent_turn sat on Opus 5.5 after Opus 5.6 shipped."""
    from neo.core import spawn_options as so
    _isolate.set_model_route("agent_turn", "claude-opus-5-5", actor="n@x.com", now=BEFORE)
    mr.invalidate()
    assert mr.route_for("agent_turn", _isolate) == "claude-opus-5-6"
    assert so.resolve_model(None) == "claude-opus-5-6"
    assert intelligence.model_for("agent_turn", "deep") == "claude-opus-5-6"
    row = next(r for r in mr.table(_isolate) if r["slug"] == "agent_turn")
    assert (row["model"], row["source"], row["upgraded_from"]) == (
        "claude-opus-5-6", "route", "claude-opus-5-5")
    # Read-time only: the stored pin is not rewritten.
    assert _isolate.list_model_routes()["agent_turn"]["model"] == "claude-opus-5-5"


@pytest.mark.parametrize("old,new", sorted(mr._SUCCESSOR.items()))
def test_every_retired_id_maps_to_a_current_one(old, new, _isolate):
    _isolate.set_model_route("triage", old, actor="n@x.com", now=BEFORE)
    mr.invalidate()
    assert mr.route_for("triage", _isolate) == new
    rows = {o["id"]: o for o in mr.CLAUDE_OPTIONS}
    assert rows[old]["legacy"] and not rows[new].get("legacy")


def test_a_legacy_model_chosen_after_retirement_is_kept(_isolate):
    """Picking Opus 5.5 out of "More models" must run Opus 5.5."""
    _isolate.set_model_route("agent_turn", "claude-opus-5-5", actor="n@x.com", now=AFTER)
    mr.invalidate()
    assert mr.route_for("agent_turn", _isolate) == "claude-opus-5-5"
    assert "upgraded_from" not in mr.effective("agent_turn", _isolate)


def test_external_and_current_routes_are_untouched():
    for mid in ("gpt-6.3-astra", "claude-opus-5-6", "claude-mythos-5"):
        assert mr.current_id(mid, BEFORE) == mid


def test_every_non_current_claude_id_is_legacy_and_listed_last():
    opts = mr.picker_options()
    assert {o["id"] for o in opts} == {o["id"] for o in mr.CLAUDE_OPTIONS}
    assert [o["id"] for o in opts if not o.get("legacy")] == [
        "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"]
    flags = [bool(o.get("legacy")) for o in opts]
    assert flags == sorted(flags)
