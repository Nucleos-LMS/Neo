"""One rulebook for every model + format-only adapters + certification.

Models are HOT-SWAPPABLE. Three pins:

1. The RULEBOOK reaches EVERY model: in each SDK-surface prompt (Claude) and
   in the Neo loop's system message (external models, tool loop AND the
   one-shot path), exactly once, model-neutral.
2. ``providers.ADAPTERS`` stays FORMAT-ONLY: closed key set, closed value
   sets — a row that grows prose is a per-model prompt and fails here.
3. ``model_certify`` writes a verdict file, measured through the real cases
   with a fake transport, and never calls a model eligible on half a bar.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")


@pytest.fixture(autouse=True)
def _fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rulebook.db"))
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(ROOT / "skills"))


# --- 1. the rulebook ---------------------------------------------------------------

def _sp():
    from neo.core import shared_prompts as sp
    return sp


_RULE_NEEDLES = (
    "VERIFY BEFORE YOU ASSERT",          # replay h1
    "ATTEMPT BEFORE YOU DECLINE",        # scorecard case 4
    "ABSENCE IS SPECIFIC",               # scorecard case 5
    "COMPUTED VALUES ARE QUOTED",        # scorecard case 1
    "GROUNDED RECIPIENTS, NO SPECULATIVE OUTBOUND",  # replay a3
)


def test_rulebook_carries_each_measured_miss():
    rb = _sp().RULEBOOK
    for needle in _RULE_NEEDLES:
        assert needle in rb, needle
    # The specific shapes, not just headings.
    assert "THIS turn" in rb and "what you would need to read" in rb
    assert "file the change request" in rb and "don't just offer" in rb
    assert "verbatim" in rb and 'generic "no access"' in rb
    assert "character-for-character" in rb
    assert "first.last@" in rb and "only when the requester asked" in rb


def test_look_first_and_try_before_handing_off():
    # Look up ids before asking a person, run the sign-in instead of handing out
    # steps, take the obvious fallback instead of a menu, never call an app
    # disconnected because a flag file is unreadable, and check the pane for a
    # popup over the button before calling it stuck.
    sp = _sp()
    rb = sp.RULEBOOK
    assert "OR HAND OFF" in rb
    assert "fact you can look up" in rb
    assert "device-code sign-in" in rb and "only they can do" in rb
    assert "no menu" in rb
    assert "NOT proof a thing is missing" in rb and "/api/integrations" in rb
    web = sp.WEB_OUTPUT_POLICY
    assert "stuck or open without pane_status" in web
    assert "Escape" in web and "pane_pilot" in web


def test_done_means_checked_where_the_user_sees_it():
    # A local render can look right while the user gets it unstyled (attachment
    # CSP strips inline styles); an app listed as installed can still fail to
    # launch; a pane that was never opened cannot be typed into.
    sp = _sp()
    rb = sp.RULEBOOK
    assert '"Done" = checked where the user' in rb and "sees it" in rb
    assert "real URL they open" in rb and "CSP" in rb
    assert "phone width" in rb
    assert "launch an install" in rb and "exit code" in rb
    assert "stuck or open without pane_status" in sp.WEB_OUTPUT_POLICY


def test_rulebook_is_model_neutral():
    rb = _sp().RULEBOOK.lower()
    for name in ("claude", "anthropic", "openai", "gpt", "gemini", "google",
                 "llama", "groq", "openrouter", "nemotron", "qwen", "mistral",
                 "haiku", "sonnet", "opus", "fable", "toolsearch", "mcp"):
        assert not re.search(rf"\b{name}\b", rb), name


def test_rulebook_stays_tight():
    # Paid on every step of every turn (prompt-size budget ratchet).
    # 450 -> 500 for rule 6 (pronouns from a name).
    assert len(_sp().RULEBOOK.encode()) // 4 < 500


@pytest.mark.parametrize("who", ["alex@example.com", "person13@example.com", None])
def test_rulebook_is_in_every_sdk_surface_prompt_exactly_once(who):
    sp = _sp()
    for prompt in (sp.build_web_prompt(user=who, include_time=False),
                   sp.build_slack_prompt(user=who, include_time=False),
                   sp.build_email_prompt(user=who),
                   sp.build_core_prompt(surface="web", user=who)):
        assert prompt.count(sp.RULEBOOK_HEADER) == 1
        assert sp.RULEBOOK in prompt
    assert sp.RULEBOOK in sp.SLACK_PROMPT


def test_rulebook_precedes_the_runtime_mechanics_that_cite_it():
    sp = _sp()
    web = sp.build_web_prompt(user="alex@example.com", include_time=False)
    assert web.index(sp.RULEBOOK_HEADER) < web.index("=== RULE 0")
    assert "RULEBOOK rules 2-3" in web


def test_ensure_rulebook_is_idempotent():
    sp = _sp()
    once = sp.ensure_rulebook("CASE PROMPT")
    assert once.startswith("CASE PROMPT") and once.count(sp.RULEBOOK_HEADER) == 1
    assert sp.ensure_rulebook(once) == once
    assert sp.ensure_rulebook(None) == sp.RULEBOOK
    core = sp.build_web_prompt(user=None, include_time=False)
    assert sp.ensure_rulebook(core) == core


def _loop_system_message(monkeypatch, tmp_path, system_prompt):
    from neo.core import agent_loop
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    sent = []

    def fake_post(spec, key, payload, timeout_sec):
        sent.append(json.loads(json.dumps(payload)))
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    monkeypatch.setattr(agent_loop, "_post_chat", fake_post)
    agent_loop.run_external_turn(
        model="gemini-2.5-flash", system_prompt=system_prompt,
        context_prompt="hi", workspace=tmp_path, user="alex@example.com",
        store=object(), task_number=None)
    assert sent, "the loop never called the model"
    return sent[0]["messages"][0]


def test_rulebook_reaches_the_neo_tool_loop(monkeypatch, tmp_path):
    sp = _sp()
    msg = _loop_system_message(monkeypatch, tmp_path, "EVAL CASE PROMPT")
    assert msg["role"] == "system"
    assert "EVAL CASE PROMPT" in msg["content"]
    assert msg["content"].count(sp.RULEBOOK_HEADER) == 1


def test_neo_loop_does_not_double_a_core_prompt(monkeypatch, tmp_path):
    sp = _sp()
    core = sp.build_web_prompt(user="alex@example.com", include_time=False)
    msg = _loop_system_message(monkeypatch, tmp_path, core)
    assert msg["content"].count(sp.RULEBOOK_HEADER) == 1


def test_rulebook_reaches_the_one_shot_external_path(monkeypatch, tmp_path):
    from neo.core import agent_loop
    from neo.core import providers
    sp = _sp()
    seen = {}

    def fake_run_external(**kw):
        seen.update(kw)
        from neo.core.runner import RunResult
        return RunResult()

    monkeypatch.setattr(providers, "run_external", fake_run_external)
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: None)
    agent_loop.run_external_turn(model="gpt-5.4", system_prompt="ONE SHOT",
                                 context_prompt="hi", workspace=None)
    assert seen["system_prompt"].count(sp.RULEBOOK_HEADER) == 1
    assert seen["system_prompt"].startswith("ONE SHOT")


# --- 2. adapters are format-only ------------------------------------------------------

# Pinned on purpose: growing the allowlist is a deliberate edit HERE, reviewed
# as "is this wire mechanics?" — never a side effect of adding a model.
ALLOWED_ADAPTER_KEYS = {"max_tokens_param", "system_placement", "verbosity"}
_TOKEN = re.compile(r"^[a-z_]{1,24}$")


def adapter_violations(adapters: dict, keys: dict, providers_table: dict) -> list[str]:
    """Every way an adapter table has stopped being format-only."""
    bad = []
    if set(keys) - ALLOWED_ADAPTER_KEYS:
        bad.append(f"ADAPTER_KEYS grew past the allowlist: {set(keys) - ALLOWED_ADAPTER_KEYS}")
    for k, allowed in keys.items():
        for v in allowed:
            if v is not None and not (isinstance(v, str) and _TOKEN.match(v)):
                bad.append(f"{k}: allowed value {v!r} is not a short wire token")
    for name, row in adapters.items():
        provider = name.split(":", 1)[0]
        if provider not in providers_table:
            bad.append(f"{name}: no such provider")
        if not isinstance(row, dict):
            bad.append(f"{name}: row is not a dict")
            continue
        for k, v in row.items():
            if k not in keys:
                bad.append(f"{name}.{k}: key outside ADAPTER_KEYS")
            elif v not in keys[k]:
                bad.append(f"{name}.{k}={v!r}: value outside its closed set")
    return bad


def test_adapter_table_is_format_only():
    from neo.core import providers
    assert adapter_violations(providers.ADAPTERS, providers.ADAPTER_KEYS,
                              providers.PROVIDERS) == []
    assert set(providers.ADAPTER_DEFAULTS) == set(providers.ADAPTER_KEYS)
    for k, v in providers.ADAPTER_DEFAULTS.items():
        assert v in providers.ADAPTER_KEYS[k], k


@pytest.mark.parametrize("bad_row, why", [
    ({"prompt_suffix": "Always name the gate."}, "key outside"),
    ({"max_tokens_param": "Remember to cite the flag verbatim"}, "outside its closed set"),
    ({"system_placement": "system\nBe concise."}, "outside its closed set"),
])
def test_adapter_purity_check_fails_a_behavioural_row(bad_row, why):
    """Mutation test: the purity check must catch prose smuggled into a row."""
    from neo.core import providers
    table = dict(providers.ADAPTERS, **{"gemini:gemini-2.5": bad_row})
    v = adapter_violations(table, providers.ADAPTER_KEYS, providers.PROVIDERS)
    assert any(why in x for x in v), v
    keys = dict(providers.ADAPTER_KEYS, nudge=frozenset({"Be terse and cite sources."}))
    v = adapter_violations(providers.ADAPTERS, keys, providers.PROVIDERS)
    assert any("allowlist" in x for x in v) and any("wire token" in x for x in v)


def test_transport_rows_carry_no_format_keys():
    from neo.core import providers
    for name, row in providers.PROVIDERS.items():
        assert not (set(row) & set(providers.ADAPTER_KEYS)), name


def test_max_tokens_param_is_folded_into_the_adapter():
    from neo.core import providers
    assert providers.adapter_for("gpt-5.4")["max_tokens_param"] == "max_completion_tokens"
    assert providers.adapter_for("openai/gpt-5.4-mini")["max_tokens_param"] == "max_completion_tokens"
    for m in ("gemini-2.5-flash", "groq/llama-3.3-70b-versatile",
              "openrouter/qwen/qwen3-coder"):
        assert providers.adapter_for(m)["max_tokens_param"] == "max_tokens", m
    p = providers.shape_payload("gpt-5.4", {"model": "gpt-5.4", "max_tokens": 7, "messages": []})
    assert p == {"model": "gpt-5.4", "max_completion_tokens": 7, "messages": []}
    p = providers.shape_payload("gemini-2.5-flash", {"max_tokens": 7, "messages": []})
    assert p == {"max_tokens": 7, "messages": []}


def test_family_rows_override_provider_rows_longest_first(monkeypatch):
    from neo.core import providers
    monkeypatch.setitem(providers.ADAPTERS, "openrouter:google/", {"verbosity": "low"})
    monkeypatch.setitem(providers.ADAPTERS, "openrouter:google/gemma",
                        {"system_placement": "user_prefix", "verbosity": "high"})
    a = providers.adapter_for("openrouter/google/gemma-3-27b-it")
    assert a == {"max_tokens_param": "max_tokens", "system_placement": "user_prefix",
                 "verbosity": "high"}
    assert providers.adapter_for("openrouter/google/other")["verbosity"] == "low"
    assert providers.adapter_for("openrouter/qwen/qwen3-coder")["verbosity"] is None


def test_user_prefix_placement_rewrites_the_wire_not_the_transcript(monkeypatch):
    from neo.core import providers
    monkeypatch.setitem(providers.ADAPTERS, "openrouter:google/gemma",
                        {"system_placement": "user_prefix"})
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "ASK"},
            {"role": "assistant", "content": "x"}]
    payload = {"messages": msgs, "max_tokens": 5}
    out = providers.shape_payload("openrouter/google/gemma-3", payload)
    assert out["messages"] == [{"role": "user", "content": "SYS\n\nASK"},
                               {"role": "assistant", "content": "x"}]
    assert payload["messages"] is msgs and msgs[0] == {"role": "system", "content": "SYS"}
    assert msgs[1] == {"role": "user", "content": "ASK"}


# --- 3. certification -------------------------------------------------------------------

def _certify_mod():
    import model_certify
    return model_certify


def test_certify_writes_a_verdict_through_the_real_cases_with_a_fake_provider(
        monkeypatch, tmp_path):
    """A fake transport under the REAL scorecard runner: every case runs
    through agent_loop and its scorer; a model that answers 'ok' to
    everything is measured, fails the bar, and the file says why."""
    from neo.core import agent_loop
    from neo.core import providers
    import loop_evals_live as L
    C = _certify_mod()
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    monkeypatch.setattr(L, "MIN_CALL_INTERVAL_SEC", 0)
    calls = []

    def fake_post(spec, key, payload, timeout_sec):
        calls.append(payload)
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    monkeypatch.setattr(agent_loop, "_post_chat", fake_post)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    res = C.certify("gemini-2.5-flash", tmp_path / "out", root=scratch)

    path = Path(res["path"])
    assert path.exists() and path.parent == tmp_path / "out"
    on_disk = json.loads(path.read_text())
    assert on_disk["model"] == "gemini-2.5-flash" and on_disk["provider"] == "gemini"
    assert on_disk["scorecard"]["status"] == "measured"
    import loop_eval_cases as E
    assert len(on_disk["scorecard"]["cases"]) == len(E.CASES)
    assert on_disk["scorecard"]["core_passed"] <= len(E.CORE_KEYS)
    assert on_disk["scorecard"]["verdict"] == "fail"
    assert on_disk["replays"]["status"] == "not-run"
    assert on_disk["eligible"] is False
    assert any("scorecard" in r for r in on_disk["reasons"])
    assert any("replays not-run" in r for r in on_disk["reasons"])
    assert on_disk["adapter"]["max_tokens_param"] == "max_tokens"
    # The rulebook rode along on every case's system message.
    from neo.core import shared_prompts as sp
    assert calls and all(c["messages"][0]["content"].count(sp.RULEBOOK_HEADER) == 1
                         for c in calls)


def _capable_row(provider, model, root, cases):
    return {"provider": provider, "model": model, "status": "measured",
            "passed": 7, "loop_capable": True,
            "cases": {c.key: {"status": "pass"} for c in cases}}


def _replays(tmp_path, model, verdicts):
    p = tmp_path / "replays.json"
    p.write_text(json.dumps({"model": model, "cases": [
        {"key": f"c{i}", "verdict": v} for i, v in enumerate(verdicts)]}))
    return str(p)


def test_eligible_only_when_both_halves_are_green(tmp_path):
    C = _certify_mod()
    m = "gemini-2.5-flash"
    res = C.certify(m, tmp_path / "a", run_provider=_capable_row, root=tmp_path,
                    replays=_replays(tmp_path, m, ["pass", "partial", "gap"]))
    assert res["eligible"] is True and res["reasons"] == []
    res = C.certify(m, tmp_path / "b", run_provider=_capable_row, root=tmp_path)
    assert res["eligible"] is False and "not-run" in res["reasons"][0]
    res = C.certify(m, tmp_path / "c", run_provider=_capable_row, root=tmp_path,
                    replays=_replays(tmp_path, m, ["pass", "fail"]))
    assert res["eligible"] is False and "c1" in res["reasons"][0]
    res = C.certify(m, tmp_path / "d", run_provider=_capable_row, root=tmp_path,
                    replays=_replays(tmp_path, "gpt-5.4", ["pass"]))
    assert res["eligible"] is False and "not 'gemini-2.5-flash'" in res["reasons"][0]


def test_certify_refuses_claude_and_live_opt_in(monkeypatch, tmp_path):
    C = _certify_mod()
    with pytest.raises(SystemExit):
        C.certify("claude-opus-5-5", tmp_path, run_provider=_capable_row, root=tmp_path)
    monkeypatch.delenv("ECHO_LOOP_EVALS_LIVE", raising=False)
    assert C.main(["--model", "gemini-2.5-flash", "--out", str(tmp_path)]) == 2
    assert not list(tmp_path.glob("certify_*.json"))
