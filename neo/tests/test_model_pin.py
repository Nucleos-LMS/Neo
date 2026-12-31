"""Regression test for the Sonnet auto-downgrade bug.

Real attempt being replicated: The Slack channel's Bash spawn used
Opus 4.7 1M, but Python subprocess.Popen(claude --print ...) auto-
downgraded to Sonnet. Sonnet's ToolSearch heuristics are weak: poor
keywords, empty matches, "MCP not loaded" confabulation. Fix in
runner.py adds an explicit `--model` to the spawn args.

These tests pin the model flag so a refactor can't silently drop it. The
default's VALUE has moved twice since (opus-4-8[1m] -> claude-fable-5) and now
lives in spawn_options.resolve_model -- see
test_runner_default_model_is_a_frontier_model for what is actually pinned and
why it is a class of models rather than one literal.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
def test_runner_pins_opus_model_flag():
    """The Claude spawn cmd must include `--model claude-opus-4-8[1m]`
    (or whatever NEO_MODEL env is set to). Without --model, the
    binary auto-downgrades to Sonnet in non-interactive mode."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "runner.py").read_text()
    assert '"--model", NEO_MODEL' in src or \
           "'--model', NEO_MODEL" in src, (
        "runner.py must pass --model to the spawn cmd; without it, "
        "claude-code auto-downgrades to Sonnet in subprocess context"
    )


def test_runner_default_model_is_a_frontier_model():
    """The default model must be a current frontier model, resolved in ONE place.

    Two things changed under this test since it was written:

    1. Location. An earlier change moved the default out of runner.py into
       spawn_options.resolve_model(), which is now the single home for the
       decision (the CLI subprocess, the SDK path, and the session daemon all
       call it). Grepping runner.py for the literal can no longer see it.
    2. Value. Another deliberately replaced the `claude-opus-4-8[1m]` fallback
       with `claude-fable-5`. The old pin is doubly stale: opus-4-8 is a
       previous-generation model, and the `[1m]` suffix is obsolete because
       every current model is 1M-context by default.

    So this asserts the intent that survived -- resolve_model owns the default,
    and that default is a current frontier model -- rather than re-pinning a
    literal that a deliberate change would have to fight.
    """
    from neo.core import spawn_options

    # The default lives in resolve_model, keyed off NEO_MODEL.
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "spawn_options.py").read_text()
    assert 'os.environ.get("NEO_MODEL"' in src, (
        "spawn_options.resolve_model must read the NEO_MODEL env override"
    )

    # An explicit per-call model always wins (voice runs a cheaper class).
    assert spawn_options.resolve_model("claude-haiku-4-5") == "claude-haiku-4-5"

    # With no override at all, the fallback must be a current frontier model.
    # Routes off: this asserts the FLOOR under the agent_turn route, not
    # whatever row happens to be set in a live state.db.
    saved = os.environ.pop("NEO_MODEL", None)
    saved_routes = os.environ.get("ECHO_MODEL_ROUTES")
    os.environ["ECHO_MODEL_ROUTES"] = "0"
    try:
        default = spawn_options.resolve_model(None)
    finally:
        if saved is not None:
            os.environ["NEO_MODEL"] = saved
        if saved_routes is None:
            os.environ.pop("ECHO_MODEL_ROUTES", None)
        else:
            os.environ["ECHO_MODEL_ROUTES"] = saved_routes

    FRONTIER = {"claude-fable-5-2", "claude-opus-5-6"}
    assert default in FRONTIER, (
        f"default model {default!r} is not a current frontier model {sorted(FRONTIER)}. "
        "Sonnet/Haiku are a downgrade for the Slack + triage brain, and a "
        "previous-generation id (claude-opus-4-x) or a '[1m]' context suffix is "
        "stale -- every current model is 1M-context by default."
    )
    assert "[1m]" not in default, (
        "the '[1m]' context suffix is obsolete; current models are 1M by default"
    )


def test_runner_model_pin_happens_unconditionally():
    """The --model flag must be in the BASE cmd, not behind an if-branch
    that only fires for resume vs fresh sessions."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "runner.py").read_text()
    # The base cmd is defined as `cmd: list[str] = [...]` then later
    # extended with `if resume: cmd += [...]`. The --model flag must
    # appear BEFORE any of those conditional `cmd +=` lines.
    base_cmd_start = src.find("cmd: list[str] = [")
    assert base_cmd_start > 0, "expected `cmd: list[str] = [` in runner.py"
    # Find the first `if resume` or `cmd +=` after the base assignment —
    # everything between base_cmd_start and that point is the unconditional
    # block.
    next_conditional = src.find("if resume", base_cmd_start)
    if next_conditional < 0:
        next_conditional = src.find("cmd +=", base_cmd_start)
    assert next_conditional > base_cmd_start
    base_cmd_block = src[base_cmd_start:next_conditional]
    assert "--model" in base_cmd_block, (
        "--model must be in the unconditional cmd list (before any "
        "`if resume:` or `cmd +=` branches), not a conditional branch"
    )


# --------------------------------------------------------------------------- #
# Fable is not a default anywhere
# --------------------------------------------------------------------------- #
#
# The owner asked for a different default model. Two concrete reasons
# behind the preference: $10/$50 per MTok vs Opus 5's $5/$25 for the same 1M
# context, and mid-turn text and DRAFT_CARD / CONNECT_CARD markers that could
# arrive as empty thinking blocks, so a reply could be lost.
#
# It stays SELECTABLE per task. It must not be what anything falls back to.

def test_the_resolved_default_is_opus_5_6():
    import sys
    from pathlib import Path
    import os
    from neo.core import spawn_options

    # Routes off: the test pins the FLOOR (what a box with no routes table
    # resolves), not the agent_turn row a live state.db may carry.
    prior = os.environ.pop("NEO_MODEL", None)
    prior_routes = os.environ.get("ECHO_MODEL_ROUTES")
    os.environ["ECHO_MODEL_ROUTES"] = "0"
    try:
        assert spawn_options.resolve_model() == "claude-opus-5-6"
        assert spawn_options.resolve_model(None) == "claude-opus-5-6"
    finally:
        if prior is not None:
            os.environ["NEO_MODEL"] = prior
        if prior_routes is None:
            os.environ.pop("ECHO_MODEL_ROUTES", None)
        else:
            os.environ["ECHO_MODEL_ROUTES"] = prior_routes


def test_no_module_hardcodes_fable_as_a_default():
    """One selectable-option entry is fine; a DEFAULT or a pin is not."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    offenders = []
    for pat in ("*.py", "*.ts", "*.tsx", "*.service"):
        for f in repo.rglob(pat):
            sf = str(f)
            if any(x in sf for x in (".venv", "node_modules", "/.git/",
                                     "/tests/", ".claude/worktrees")):
                continue
            if f.name == "model_prices.py":
                continue          # the rate card prices EVERY model; naming one is not choosing it
            in_successor = False   # inside a multi-line `_SUCCESSOR = {` map
            for i, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("_SUCCESSOR = {") and not stripped.endswith("}"):
                    in_successor = True
                    continue
                if in_successor:
                    if stripped.startswith("}"):
                        in_successor = False
                    continue          # retired id -> its successor, not a default
                if "claude-fable-5" not in line:
                    continue
                if stripped.startswith(("#", "//", "*")):
                    continue          # a comment explaining the history
                if '"id": "claude-fable-5' in line or "id: 'claude-fable-5" in line:
                    continue          # the deliberate per-task options (py + tsx quoting)
                if stripped.startswith(("_LEGACY_MODEL_IDS =", "_SUCCESSOR =")):
                    continue          # old pins still validate / map to their successor
                offenders.append(f"{f.relative_to(repo)}:{i}: {stripped}")
    assert not offenders, "Fable must not be a default:\n  " + "\n  ".join(offenders)


def test_fable_is_still_offered_per_task():
    """Dropped as the default, NOT removed — the picker must still list it."""
    import sys
    from pathlib import Path
    from neo.web.routes.api import SELECTABLE_MODELS, _MODEL_IDS

    assert SELECTABLE_MODELS[0]["id"] == "", "first row is the default row"
    assert SELECTABLE_MODELS[0]["label"] == "Opus 5.6", (
        "the default row's label must match resolve_model(), or the UI lies"
    )
    assert "claude-fable-5" in _MODEL_IDS, "still selectable per task"
    assert "claude-fable-5-2" in {m["id"] for m in SELECTABLE_MODELS}, (
        "Fable 5.2 must remain a picker row"
    )


def test_triage_pins_its_own_model_explicitly():
    """Triage must pass model= on every run_claude call, resolved WITHOUT
    NEO_MODEL.

    The neo-triage.service unit pinned Sonnet via Environment=NEO_MODEL,
    but systemd's EnvironmentFile= (the Slack channel .env, which carries the org-wide
    NEO_MODEL) overrides Environment= lines regardless of order in the
    unit — so hourly triage silently ran the deep model for months. An explicit model= on the call is the
    only pin systemd can't take away."""
    import re
    src = (Path(__file__).resolve().parents[2] / "neo/domain/triage.py").read_text()
    calls = re.findall(r"run_claude\((?:[^()]|\([^()]*\))*\)", src)
    assert calls, "expected run_claude call sites in triage.py"
    for call in calls:
        assert "model=" in call, (
            "every triage run_claude call must pin model= explicitly; "
            "env-based pinning is what systemd silently broke:\n" + call
        )


def test_triage_model_ignores_neo_model(monkeypatch):
    """_triage_model must resolve Sonnet-tier even when the process env
    carries the org-wide NEO_MODEL (the poisoned path)."""
    monkeypatch.setenv("NEO_MODEL", "claude-opus-5")
    monkeypatch.delenv("TRIAGE_MODEL", raising=False)
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")  # the FLOOR, not a live row
    from neo.domain import triage
    from neo.core.intelligence import STANDARD_MODEL
    assert triage._triage_model() == STANDARD_MODEL

    monkeypatch.setenv("TRIAGE_MODEL", "claude-haiku-4-5-20251001")
    assert triage._triage_model() == "claude-haiku-4-5-20251001", (
        "TRIAGE_MODEL env must still override (documented knob)"
    )


def test_triage_model_consults_the_routes_table(monkeypatch):
    """A `triage` route row set in Settings > Models must actually reach the
    sweep — triage pins model= explicitly, so without this consult the row
    is silently ignored. Route beats the env knob; a raising lookup fails
    open to the knob."""
    from neo.domain import triage
    from neo.domain import model_routing as mr

    monkeypatch.setenv("TRIAGE_MODEL", "claude-from-env")
    monkeypatch.setattr(mr, "route_for", lambda purpose, store=None: (
        "claude-sonnet-5-5" if purpose == "triage" else None))
    assert triage._triage_model() == "claude-sonnet-5-5"

    def _boom(purpose, store=None):
        raise RuntimeError("routes table on fire")

    monkeypatch.setattr(mr, "route_for", _boom)
    assert triage._triage_model() == "claude-from-env"


# ---------------------------------------------------------------------------
# Per-turn spend accounting (so a monthly ceiling can be enforced).
# Lives here because the thing under test is spawn_options, same as
# resolve_model above: how Neo invokes Claude, and now what that cost.
# ---------------------------------------------------------------------------

def _spawn_options():
    from neo.core import spawn_options  # noqa: WPS433
    return spawn_options


def test_turn_cost_prefers_per_model_breakdown():
    """A turn that fell back mid-flight bills against more than one model;
    summing modelUsage is the only way to catch both halves."""
    so = _spawn_options()

    class R:
        model_usage = {
            "claude-opus-5": {"costUSD": 0.40},
            "claude-haiku-4-5": {"costUSD": 0.02},
        }
        total_cost_usd = 999.0  # must NOT win over the breakdown

    assert abs(so.turn_cost_usd(R()) - 0.42) < 1e-9


def test_turn_cost_reads_raw_cli_json_and_fallbacks():
    """The CLI stream-json path never builds the SDK dataclass, so the raw
    camelCase dict must work too — and total_cost_usd is the fallback when
    no per-model breakdown is present."""
    so = _spawn_options()
    assert abs(so.turn_cost_usd({"modelUsage": {"a": {"costUSD": 0.25}}}) - 0.25) < 1e-9
    assert abs(so.turn_cost_usd({"total_cost_usd": 1.25}) - 1.25) < 1e-9
    assert abs(so.turn_cost_usd({"totalCostUSD": 2.5}) - 2.5) < 1e-9

    class RunResultish:
        cost_usd = 0.73

    assert abs(so.turn_cost_usd(RunResultish()) - 0.73) < 1e-9


def test_turn_cost_never_raises_on_garbage():
    """Accounting must never be able to fail a turn that already succeeded —
    every unparseable shape is 0.0, not an exception."""
    so = _spawn_options()
    for junk in (None, {}, 7, "nope", object(), {"modelUsage": "wat"}):
        assert so.turn_cost_usd(junk) == 0.0


def test_record_turn_cost_tolerates_a_store_without_the_column(monkeypatch):
    """An older store (stripped test envs, a box mid-deploy) has no
    add_task_cost. That must be a no-op, not a crash in the turn path.
    (A MISSING store is no longer skipped: the settle opens the default store
    so the spend is not lost. With no store anywhere it is 0.)"""
    so = _spawn_options()
    from neo.core import storage as _st
    monkeypatch.setattr(_st, "open_default_store", lambda *a, **k: None)

    class NoMethod:
        pass

    assert so.record_turn_cost(NoMethod(), 1, {"total_cost_usd": 1.0}) == 0.0
    assert so.record_turn_cost(None, 1, {"total_cost_usd": 1.0}) == 0.0
    assert so.record_turn_cost(object(), None, {"total_cost_usd": 1.0}) == 0.0

    calls, rows, seen = [], [], set()

    class Good:
        def add_task_cost(self, tn, usd):
            calls.append((tn, usd))

        def log_model_spend(self, **kw):       # INSERT OR IGNORE by attempt_id
            if kw.get("attempt_id") in seen:
                return False
            seen.add(kw.get("attempt_id"))
            rows.append(kw)
            # the task total rides on the SAME write (one transaction), so
            # it can only move when the ledger row was new
            if kw.get("task_usd"):
                calls.append((kw.get("task_number"), kw["task_usd"]))
            return True

    g = Good()
    assert abs(so.record_turn_cost(g, 42, {"total_cost_usd": 0.5}, attempt_id="a1") - 0.5) < 1e-9
    assert calls == [(42, 0.5)]
    # Idempotent settle: the same attempt again writes nothing and adds nothing.
    assert so.record_turn_cost(g, 42, {"total_cost_usd": 0.5}, attempt_id="a1") == 0.0
    assert calls == [(42, 0.5)] and len(rows) == 1
    # A store that cannot ledger does not move the task total either: the
    # total only moves with a ledger row, or a re-settle would double it.
    class NoLedger:
        def add_task_cost(self, tn, usd):
            calls.append((tn, usd))
    assert so.record_turn_cost(NoLedger(), 43, {"total_cost_usd": 0.5}) == 0.0
    # Unknown spend is NOT $0: no result cost -> an unpriced row (usd None).
    so.record_turn_cost(g, 44, {"is_error": True}, attempt_id="a2")
    assert rows[-1]["usd"] is None and rows[-1]["model"] == "unknown"


def test_store_accumulates_cost_across_workers(tmp_path):
    """Stacked workers on one task are a real condition here, so the write
    must be relative (cost_usd + ?) — two workers finishing must SUM, not
    clobber each other down to the last one home."""
    from neo.core.storage import Store  # noqa: WPS433

    store = Store(tmp_path / "state.db")
    tn, _created = store.get_or_create_task(
        thread_ts="web-costtest", session_uuid="u1",
        conversation_id=None, local_task_id=None,
        user_message="hi", now=0, task_kind="dm_claude",
    )

    assert store.get_task(tn)["cost_usd"] == 0.0
    store.add_task_cost(tn, 0.25)
    store.add_task_cost(tn, 0.50)
    task = store.get_task(tn)
    assert abs(task["cost_usd"] - 0.75) < 1e-9
    assert task["cost_turns"] == 2

    # Non-positive and unknown-task writes are no-ops, never exceptions.
    store.add_task_cost(tn, 0)
    store.add_task_cost(tn, -5)
    store.add_task_cost(999999, 1.0)
    assert abs(store.get_task(tn)["cost_usd"] - 0.75) < 1e-9

    # The backfill SETS (idempotent re-derivation), it does not add.
    store.set_task_cost(tn, 12.5, 40)
    task = store.get_task(tn)
    assert abs(task["cost_usd"] - 12.5) < 1e-9 and task["cost_turns"] == 40


def test_backfill_counts_turns_not_api_calls():
    """The backfill's turn count must mean the same thing as the live one.

    ``record_turn_cost`` bumps ``cost_turns`` once per FINISHED TURN, so the
    backfill has to count prompts, not assistant records. Counting assistant
    records counts API calls -- one turn is a whole tool loop, and a sweeper
    thread read 5,000 "turns" where 200 prompts had been sent.
    """
    import importlib.util

    path = (Path(__file__).resolve().parent.parent.parent
            / "tools" / "backfill_task_cost.py")
    spec = importlib.util.spec_from_file_location("backfill_task_cost", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # A real prompt -- string content, or blocks with no tool_result.
    assert mod._is_turn_start({"type": "user", "message": {"content": "hi"}})
    assert mod._is_turn_start({"type": "user", "message": {"content": [
        {"type": "text", "text": "do the thing"}]}})

    # The tool loop talking to itself is NOT a turn.
    assert not mod._is_turn_start({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "ok"}]}})
    assert not mod._is_turn_start({"type": "assistant", "message": {}})
    assert not mod._is_turn_start({"type": "user", "isSidechain": True,
                                   "message": {"content": "subagent"}})
    assert not mod._is_turn_start({"type": "user", "isMeta": True,
                                   "message": {"content": "caveat"}})
