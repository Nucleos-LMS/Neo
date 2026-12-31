"""The B6.5 dispatch seam (neo/core/engine.py): one place decides how a turn
runs, and every surface obeys it.

Before the seam, three call sites made the model/backend decision and two of
them made it wrong on web: neo_session handed a GPT id straight to the
Claude SDK, and routes/tasks._execute_neo_turn passed NO model to the runner
at all — which is why multi-model (E4.1) was live on Slack/email and dead on
web. These tests pin each wire.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import engine  # noqa: E402


class _NoSeat:
    """A store that answers: this person has no seat (a store
    outage refuses, so option-shape tests hand the router a real answer)."""
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who): return {}
    def get_seat_token(self, who): return None
    def seat_status(self, who): return {}


# --- the decision itself -------------------------------------------------------

def test_an_external_model_routes_to_its_provider():
    d = engine.decide("gpt-5.4")
    assert d.backend == engine.EXTERNAL
    assert d.provider == "openai"


def test_a_claude_model_runs_on_the_claude_harness_by_default(monkeypatch):
    """The rollback: a Claude id with no runtime pin runs on the
    SDK/CLI harness again; Neo's loop is the per-thread opt-in."""
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)
    d = engine.decide("claude-opus-5-5", backend="sdk")
    assert d.backend == engine.SDK
    d = engine.decide("claude-opus-5-5", backend="cli")
    assert d.backend == engine.CLI
    d = engine.decide("claude-opus-5-5", runtime=engine.RUNTIME_NEO)
    assert d.backend == engine.EXTERNAL
    assert d.provider == "anthropic"
    assert d.model == "neo/claude-opus-5-5"


def test_the_default_turn_resolves_then_runs_in_neos_loop_on_optin(monkeypatch):
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)
    monkeypatch.setenv("NEO_MODEL", "claude-test-default")
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")
    d = engine.decide(None, runtime=engine.RUNTIME_NEO)
    assert d.backend == engine.EXTERNAL
    assert d.provider == "anthropic"
    assert d.model == "neo/claude-test-default"
    # ... and WITHOUT the opt-in the same turn stays on the SDK harness.
    d = engine.decide(None)
    assert d.backend == engine.SDK


def test_an_already_prefixed_neo_id_is_not_double_prefixed(monkeypatch):
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    d = engine.decide("neo/claude-sonnet-5-5")
    assert d.backend == engine.EXTERNAL
    assert d.model == "neo/claude-sonnet-5-5"


def test_a_routed_external_default_goes_to_its_own_provider(monkeypatch):
    """If the agent_turn route names a non-Claude model, the default turn
    belongs to that provider, not to the anthropic prefix."""
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.setenv("NEO_MODEL", "gpt-5.4")
    monkeypatch.setenv("ECHO_MODEL_ROUTES", "0")
    d = engine.decide(None)
    assert d.backend == engine.EXTERNAL
    assert d.provider == "openai"
    assert d.model == "gpt-5.4"


def test_break_glass_env_restores_the_claude_backends(monkeypatch):
    """ECHO_CLAUDE_CODE_FALLBACK=1 is the operator's way back — unit env
    only, never a setting."""
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)
    assert engine.decide("claude-opus-5").backend == engine.SDK
    assert engine.decide(None).backend == engine.SDK
    assert engine.decide("claude-opus-5", backend="cli").backend == engine.CLI
    monkeypatch.setenv("RUNNER_BACKEND", "cli")
    assert engine.decide(None).backend == engine.CLI


def test_external_wins_over_any_requested_claude_backend():
    """A GPT id on the Claude CLI is a guaranteed first-turn failure — the
    capability routes, not the caller's backend preference."""
    assert engine.decide("gpt-5.4-mini", backend="cli").backend == engine.EXTERNAL


# --- the one option builder ----------------------------------------------------

@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_MODEL", "claude-test-default")
    monkeypatch.delenv("ECHO_MAX_TURNS", raising=False)
    return tmp_path


def test_persistent_options_are_the_session_shape(ws):
    opts = engine.build_claude_options(
        workspace=ws, model=None, task_number=42,
        requester="Someone@Example.com", store=_NoSeat(), persistent=True,
    )
    assert opts.cwd == str(ws)
    assert opts.model == "claude-test-default"
    assert opts.permission_mode == "bypassPermissions"
    assert opts.max_turns == 200
    assert opts.system_prompt == {"type": "preset", "preset": "claude_code"}
    assert opts.env["ECHO_TASK_NUMBER"] == "42"
    assert opts.env["ECHO_REQUESTER"] == "someone@example.com"


def _guards_in(settings):
    # a settings file in the turn's folder may say otherwise; this one wins
    assert json.loads(settings)["disableAllHooks"] is False
    return [h["command"].rsplit("/", 1)[1] for e in json.loads(settings)["hooks"]["PreToolUse"]
            for h in e["hooks"]]


GUARDS = ['pretooluse_email_send.sh" || exit 2', 'pretooluse_shared_post.sh" || exit 2']


def test_every_turn_carries_the_send_guards(ws):
    """Nobody has to set them up in the service user's settings file."""
    for persistent in (True, False):
        opts = engine.build_claude_options(workspace=ws, system_job="triage", persistent=persistent)
        assert _guards_in(opts.settings) == GUARDS
        # claude.ai mail and chat connectors send without asking anyone
        assert opts.strict_mcp_config is True and not opts.mcp_servers
        assert json.loads(opts.settings)["disableClaudeAiConnectors"] is True


def test_the_command_line_run_carries_the_send_guards(ws, monkeypatch):
    from neo.core import runner
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        raise OSError("not started")
    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    monkeypatch.setattr(runner, "_resolve_claude_bin", lambda *a, **k: "claude")
    with pytest.raises(OSError, match="not started"):
        runner.run_claude("hi", ws, system_job="triage", store=_NoSeat())
    assert _guards_in(seen[0][seen[0].index("--settings") + 1]) == GUARDS
    assert "--strict-mcp-config" in seen[0] and "--mcp-config" not in seen[0]


def test_without_readable_guards_nothing_starts(ws, monkeypatch):
    from neo.core import runner, spawn_options as so
    monkeypatch.setattr(so, "__file__", str(ws / "a" / "b" / "c.py"))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(so.GuardHooksError):
        so.send_guards()
    with pytest.raises(so.GuardHooksError):
        engine.build_claude_options(workspace=ws, system_job="triage")


def test_no_requester_unsets_the_principal_rather_than_guessing(ws, monkeypatch):
    """One person's turn must never leak its principal into the next —
    the inherited env value is REMOVED, not passed through."""
    monkeypatch.setenv("ECHO_REQUESTER", "leaked@example.com")
    opts = engine.build_claude_options(workspace=ws, system_job="triage", persistent=True)
    assert "ECHO_REQUESTER" not in opts.env


def test_oneshot_options_thread_resume_and_append_the_system_prompt(ws):
    opts = engine.build_claude_options(
        workspace=ws, session_uuid="u-1", resume=True, system_job="triage", 
        system_prompt="be brief",
    )
    assert opts.resume == "u-1"
    assert opts.system_prompt == {
        "type": "preset", "preset": "claude_code", "append": "be brief",
    }
    assert getattr(opts, "max_turns", None) != 200


def test_an_oversized_system_prompt_goes_to_workspace_claude_md(ws):
    """The E2BIG guard: past the kernel's single-argv cap the prompt is
    delivered via cwd CLAUDE.md and stays OUT of the options."""
    big = "x" * 200_000
    opts = engine.build_claude_options(workspace=ws, system_job="triage", system_prompt=big)
    assert (ws / "CLAUDE.md").exists()
    assert big in (ws / "CLAUDE.md").read_text(encoding="utf-8")
    assert opts.system_prompt is None


def test_runner_and_session_build_through_the_same_seam(ws):
    """Both wrappers delegate here — the drift that made web sessions a
    hand-mirrored copy is structurally gone. Spot-check the shared env."""
    from neo.core import runner
    import neo.web.neo_session as es

    r_opts = runner._build_sdk_options(
        session_uuid=None, resume=False,
        extra_flags=["--append-system-prompt", "hi"],
        workspace=ws, model=None, task_number=7,
        requester="a@b.com", store=_NoSeat(),
    )
    s_opts = es._build_options(ws, task_number=7, requester="a@b.com", store=_NoSeat())
    for opts in (r_opts, s_opts):
        assert opts.env["ECHO_TASK_NUMBER"] == "7"
        assert opts.env["ECHO_REQUESTER"] == "a@b.com"
        assert opts.model == "claude-test-default"


# --- the session layer declines external models ---------------------------------

@pytest.mark.asyncio
async def test_a_task_pinned_to_an_external_model_never_gets_a_claude_session(
    monkeypatch, tmp_path,
):
    import neo.web.neo_session as es

    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for", lambda task: tmp_path / f"task-{task['task_number']}",
    )
    mgr = es.SessionManager(
        client_factory=lambda opts: pytest.fail(
            "a GPT-pinned task must not spawn a Claude session client"
        ),
    )
    with pytest.raises(es.SessionUnavailable):
        await mgr.submit_turn(
            object(), {"task_number": 9, "model": "gpt-5.4"}, "hello", "",
        )
    assert mgr.sessions == {}


# --- the web fallback threads the pinned model -----------------------------------

def test_execute_echo_turn_passes_the_tasks_model_to_the_runner(
    monkeypatch, tmp_path,
):
    """THE missing wire (B6.5): the web fallback executor ran every turn on
    the Claude default because runner.run never saw task['model']."""
    from neo.web.routes import tasks as tasks_mod

    seen: dict = {}

    class _FakeRunner:
        @staticmethod
        def run(**kw):
            seen.update(kw)
            return None

    class _Store:
        pass

    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: _FakeRunner)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: tmp_path)
    monkeypatch.setattr(tasks_mod, "_build_context_prompt", lambda s, n, p: p)
    monkeypatch.setattr(tasks_mod, "_resolve_claude_env", lambda: None)
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", lambda *a, **k: False,
    )

    tasks_mod._execute_neo_turn(
        _Store(),
        {"task_number": 11, "model": "gpt-5.4-mini",
         "owner_email": "alex@example.com", "thread_ts": None},
        "what's new",
    )

    assert seen, "neo.core.runner.run was never reached"
    assert seen["model"] == "gpt-5.4-mini"
    assert seen["backend"] == "cli", "Claude turns keep the proven cli backend"


def test_session_options_raise_the_sdk_json_line_limit(ws, monkeypatch):
    """The SDK reader's 1 MB default tore the session down on the first
    screenshot attachment ("JSON message exceeded maximum buffer size",
    one task, three times in six minutes). Both option shapes
    carry the raised limit; the env knob is in MB."""
    monkeypatch.delenv("ECHO_SDK_MAX_BUFFER_MB", raising=False)
    opts = engine.build_claude_options(workspace=ws, system_job="triage", persistent=True)
    assert opts.max_buffer_size == 64 * 1024 * 1024
    monkeypatch.setenv("ECHO_SDK_MAX_BUFFER_MB", "8")
    opts = engine.build_claude_options(workspace=ws, system_job="triage", persistent=False)
    assert opts.max_buffer_size == 8 * 1024 * 1024
