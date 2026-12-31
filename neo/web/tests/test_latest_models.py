"""The model line-up: prices, picker rows, the
per-model request params, and pane_pilot's fallback never forcing a
tool_choice that Sonnet 5.5 refuses."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from neo.core import intelligence, model_prices, providers


# --- prices ------------------------------------------------------------------

def test_fable_5_2_has_its_own_price_not_fable_5s():
    assert model_prices.rate_for("claude-fable-5-2")[:2] == (8.0, 40.0)
    assert model_prices.rate_for("claude-fable-5-2") != model_prices.rate_for("claude-fable-5")


@pytest.mark.parametrize("mid,inp,out", [
    ("claude-opus-5-5", 4.0, 20.0),
    ("claude-sonnet-5-5", 2.0, 10.0),
    ("claude-haiku-5-5", 0.10, 0.50),
])
def test_the_current_line_up_is_priced(mid, inp, out):
    assert model_prices.rate_for(mid)[:2] == (inp, out)


def test_dated_and_bracketed_suffixes_still_price_as_the_base_model():
    base = model_prices.rate_for("claude-sonnet-5-5")
    assert model_prices.rate_for("claude-sonnet-5-5-20261201") == base
    assert model_prices.rate_for("claude-sonnet-5-5[1m]") == base


def test_an_unknown_version_is_unpriced_not_its_ancestors_price():
    assert model_prices.rate_for("claude-fable-5-9") is None
    assert model_prices.rate_for("claude-opus-5-5-preview") is None


def test_every_catalog_model_is_priced():
    for provider, rows in providers.MODEL_CATALOG.items():
        if provider == "openrouter":
            continue  # free tier: priced at zero by its own rule
        for r in rows:
            assert model_prices.rate_for(r["id"]) is not None, r["id"]


# --- picker ------------------------------------------------------------------

def test_picker_offers_the_latest_models():
    from neo.web.routes import api
    ids = [m["id"] for m in api.SELECTABLE_MODELS]
    assert ids == ["", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"]
    labels = {m["id"]: m["label"] for m in api.SELECTABLE_MODELS}
    assert labels["claude-opus-5-6"] == "Opus 5.6"
    assert labels["claude-sonnet-5-6"] == "Sonnet 5.6"
    assert labels["claude-haiku-5-5"] == "Haiku 5.5"
    assert labels["claude-fable-5-2"] == "Fable 5.2"


def test_route_options_carry_fable_5_2_and_keep_old_ids_routable():
    from neo.domain import model_routing, bots
    ids = [o["id"] for o in model_routing.CLAUDE_OPTIONS]
    for mid in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2",
                "claude-haiku-4-5", "claude-sonnet-5", "claude-opus-5", "claude-fable-5"):
        assert mid in ids, mid
    assert bots.model_id("fable") == "claude-fable-5-2"


def test_a_thread_pinned_to_an_old_id_is_still_accepted():
    from neo.web.routes import api
    for old in ("claude-sonnet-5", "claude-fable-5", "claude-opus-5-5", "claude-sonnet-5-5"):
        assert old in api._LEGACY_MODEL_IDS


def test_catalog_has_the_chosen_openai_and_gemini_ids_and_gemini_stays_experimental():
    ids = {p: [r["id"] for r in rows] for p, rows in providers.MODEL_CATALOG.items()}
    assert ids["openai"] == ["gpt-6.3-astra", "gpt-6-luna"]
    assert ids["gemini"] == ["gemini-4-carbon", "gemini-3.8-flash"]
    for r in providers.MODEL_CATALOG["gemini"]:
        assert "experimental" in r["sub"]


# --- per-model request params ------------------------------------------------

def test_haiku_5_5_fast_calls_turn_thinking_off():
    assert intelligence.model_params("claude-haiku-5-5") == {"thinking": {"type": "disabled"}}


def test_sonnet_5_5_never_gets_disabled_thinking():
    assert intelligence.model_params("claude-sonnet-5-5")["thinking"]["type"] != "disabled"


def test_opus_5_5_runs_at_low_effort_instead_of_thinking_off():
    assert intelligence.model_params("claude-opus-5-5") == {"output_config": {"effort": "low"}}


def test_complete_json_keeps_its_format_when_effort_is_merged():
    kw = {"output_config": {"format": {"type": "json_schema"}}}
    intelligence._merge_params(kw, "claude-opus-5-5", low_latency=True)
    assert kw["output_config"] == {"format": {"type": "json_schema"}, "effort": "low"}


@pytest.mark.parametrize("mid", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"])
def test_forced_tool_choice_is_downgraded_where_it_is_rejected(mid):
    choice, suffix = intelligence.tool_choice_for(
        mid, {"type": "tool", "name": "verdict"}, [{"name": "verdict"}])
    assert choice == {"type": "auto"} and "verdict" in suffix


def test_forced_tool_choice_is_kept_on_haiku():
    forced = {"type": "any", "disable_parallel_tool_use": True}
    assert intelligence.tool_choice_for("claude-haiku-5-5", forced, []) == (forced, "")


def test_sampling_params_are_dropped_for_5_family_models():
    assert intelligence.rejects_sampling_params("claude-sonnet-5-5")
    assert intelligence.rejects_sampling_params("claude-haiku-5-5")
    assert not intelligence.rejects_sampling_params("claude-haiku-4-5")


# --- pane_pilot ----------------------------------------------------------------

@pytest.fixture()
def sent(monkeypatch):
    calls: list[dict] = []
    reply: dict = {"content": []}

    async def fake_acreate(cli, kwargs, **_kw):
        calls.append(kwargs)
        return SimpleNamespace(content=reply["content"])

    monkeypatch.setattr(intelligence, "_cached", lambda *a, **k: (object(), None))
    monkeypatch.setattr(intelligence, "_acreate", fake_acreate)
    return calls, reply


def test_pane_pilot_fallback_does_not_force_tool_choice(sent):
    from neo.core import pane_pilot
    calls, reply = sent
    reply["content"] = [SimpleNamespace(type="tool_use", name="click", input={"ref": "e1"})]
    out = asyncio.run(pane_pilot._anthropic_llm(
        "sys", "user", model_id=intelligence.PANE_PILOT_FALLBACK_MODEL))
    assert out == ("click", {"ref": "e1"})
    choice = calls[0]["tool_choice"]
    assert choice["type"] == "auto", choice
    assert calls[0].get("thinking", {}).get("type") != "disabled"


def test_pane_pilot_judge_on_sonnet_5_5_is_not_forced_and_survives_text_only(sent):
    from neo.core import pane_pilot
    calls, reply = sent
    reply["content"] = [SimpleNamespace(type="text", text="looks fine")]
    assert asyncio.run(pane_pilot._anthropic_judge("sys", "u", model_id="claude-sonnet-5-5")) is None
    assert calls[0]["tool_choice"] == {"type": "auto"}
    assert "verdict" in calls[0]["system"]


def test_pane_pilot_primary_on_haiku_5_5_keeps_forced_choice_with_thinking_off(sent):
    from neo.core import pane_pilot
    calls, reply = sent
    reply["content"] = [SimpleNamespace(type="tool_use", name="done", input={})]
    asyncio.run(pane_pilot._anthropic_llm("sys", "u", model_id="claude-haiku-5-5"))
    assert calls[0]["tool_choice"]["type"] == "any"
    assert calls[0]["thinking"] == {"type": "disabled"}


def test_model_routes_report_pane_pilots_real_default(monkeypatch):
    """/api/model-routes showed pane_pilot on the FAST tier (haiku-4-5) while
    the pilot really ran PANE_PILOT_MODEL. effective() must say what runs."""
    from neo.domain import model_routing
    for v in ("NEO_PANE_PILOT_MODEL", "ECHO_PANE_PILOT_MODEL", "PANE_PILOT_MODEL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(model_routing, "route_for", lambda *a, **k: None)
    eff = model_routing.effective("pane_pilot")
    assert eff["model"] == intelligence.PANE_PILOT_MODEL == "claude-haiku-5-5", eff
    assert intelligence.PANE_PILOT_FALLBACK_MODEL == "claude-sonnet-5-6"


# --- the refresh: Opus/Sonnet 5.6, Mythos, corrected cache reads ---

@pytest.mark.parametrize("mid,rate", [
    ("claude-opus-5-6", (4.0, 20.0, 0.20)),
    ("claude-sonnet-5-6", (2.0, 10.0, 0.10)),
    ("claude-mythos-5-2", (8.0, 40.0, 0.20)),
    ("claude-mythos-5-1", (10.0, 50.0, 0.25)),
    ("claude-mythos-5", (10.0, 50.0, 1.0)),
    ("claude-fable-5-2", (8.0, 40.0, 0.20)),     # cache read was 0.8 (wrong)
    ("claude-sonnet-5-5", (2.0, 10.0, 0.10)),    # cache read was 0.20 (wrong)
    ("claude-sonnet-5", (2.0, 10.0, 0.20)),
    ("claude-opus-5", (5.0, 25.0, 0.50)),
    ("claude-opus-4-5", (5.0, 25.0, 0.50)),
    ("claude-haiku-5-5", (0.10, 0.50, 0.01)),
])
def test_published_rates_2026_12_23(mid, rate):
    assert model_prices.rate_for(mid) == rate


def test_longest_prefix_picks_5_6_over_5():
    assert model_prices.rate_for("claude-opus-5-6-20261215") == (4.0, 20.0, 0.20)
    assert model_prices.rate_for("claude-opus-5") == (5.0, 25.0, 0.50)
    assert model_prices.rate_for("claude-sonnet-5-6[1m]") == (2.0, 10.0, 0.10)
    assert model_prices.rate_for("claude-opus-5-7") is None


def test_haiku_5_5_long_prompt_bills_the_long_tier():
    # <= 100K prompt: base tier.
    short = model_prices.usd_for("claude-haiku-5-5", 100_000, 1_000_000)
    assert short == pytest.approx((100_000 * 0.10 + 1_000_000 * 0.50) / 1e6)
    # Over 100K counting input + cache read + cache write: whole request long.
    long = model_prices.usd_for("claude-haiku-5-5", 40_000, 1_000_000, 50_000, 20_000)
    want = (40_000 * 0.50 + 1_000_000 * 2.50 + 50_000 * 0.05 + 20_000 * 0.50 * 1.25) / 1e6
    assert long == pytest.approx(want)
    # Other models have no long tier.
    assert model_prices.rate_for("claude-sonnet-5-6", 900_000) == (2.0, 10.0, 0.10)


def test_job_cost_counts_1h_cache_writes_toward_the_long_tier():
    from neo.core import job_cost
    usage = {"input_tokens": 1_000, "output_tokens": 0, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 120_000,
             "cache_creation": {"ephemeral_1h_input_tokens": 120_000}}
    usd = job_cost.price_usage("claude-haiku-5-5", usage)
    assert usd == pytest.approx((1_000 * 0.50 + 120_000 * 0.50 * job_cost._CACHE_1H_FACTOR) / 1e6)


def test_5_6_request_shaping_matches_5_5():
    for new, old in (("claude-opus-5-6", "claude-opus-5-5"), ("claude-sonnet-5-6", "claude-sonnet-5-5")):
        assert intelligence.model_params(new) == intelligence.model_params(old)
        forced = {"type": "tool", "name": "v"}
        assert intelligence.tool_choice_for(new, forced, [{"name": "v"}])[0] == {"type": "auto"}
    assert intelligence.model_params("claude-sonnet-5-6") == {"thinking": {"type": "between_tools"}}


def test_route_options_newest_per_family():
    from neo.domain import model_routing, bots
    ids = [o["id"] for o in model_routing.CLAUDE_OPTIONS]
    for mid in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-mythos-5-2",
                "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6"):
        assert mid in ids, mid
    assert bots.model_id("opus") == "claude-opus-5-6"
    assert bots.model_id("sonnet") == "claude-sonnet-5-6"
    labels = {o["id"]: o["label"] for o in model_routing.CLAUDE_OPTIONS}
    assert "(limited access)" in labels["claude-mythos-5-2"]
    # every route option is priced
    for mid in ids:
        assert model_prices.rate_for(mid) is not None, mid


def test_retired_pins_map_to_selectable_successors():
    from neo.web.routes import api
    offered = {m["id"] for m in api.SELECTABLE_MODELS}
    assert api._SUCCESSOR["claude-opus-5-5"] == "claude-opus-5-6"
    assert api._SUCCESSOR["claude-sonnet-5-5"] == "claude-sonnet-5-6"
    assert api._SUCCESSOR["claude-sonnet-5"] == "claude-sonnet-5-6"
    assert api._SUCCESSOR["claude-fable-5-1"] == "claude-fable-5-2"
    assert api._SUCCESSOR["claude-opus-4-8"] == "claude-opus-5-6"
    for old, new in api._SUCCESSOR.items():
        assert old in api._MODEL_IDS and new in offered, (old, new)


def test_default_label_follows_the_deep_tier(monkeypatch):
    from neo.web.routes import api
    assert api.default_model_label("claude-opus-5-6") == "Opus 5.6"


@pytest.mark.parametrize("mid,name", [
    ("claude-opus-5-6", "Opus 5.6"), ("claude-sonnet-5-6", "Sonnet 5.6"),
    ("claude-fable-5-2", "Fable 5.2"), ("claude-mythos-5-2", "Mythos 5.2"),
    ("claude-mythos-5", "Mythos 5"), ("claude-opus-5-6-20261215", "Opus 5.6"),
])
def test_friendly_model_names(mid, name):
    from neo.core.worker_activity import friendly_model
    assert friendly_model(mid) == name
