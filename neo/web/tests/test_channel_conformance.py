"""Four channels, ONE engine (Goal 1).

Web (composer → session worker, or the neo_worker fallback), email, Slack
and voice all dispatch a turn through the same path — ``runner.run`` for the
one-shot surfaces, ``neo.web.neo_session`` for the warm ones — and both of
those build their SDK options in ``neo.core.engine`` and install the
workspace guard at the one choke point. This module is the structural proof
plus a behavioural spot-check with the SDK faked; nothing here talks to
Claude, Slack, Graph or Twilio.

Mutation checks (each done once): plant a ``ClaudeAgentOptions(``
in any non-engine module and the first test names it; import
``claude_agent_sdk`` from an entrypoint and the second does; drop the
``requester_email`` kwarg from a channel's run() call and the contract test
fails; make email strip trailers with its own regex again and the parser
test fails.
"""
from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

import pytest


class _NoSeat:
    """A store that answers: this person has no seat (a store
    outage refuses, so option-shape tests hand the router a real answer)."""
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who): return {}
    def get_seat_token(self, who): return None
    def seat_status(self, who): return {}

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

ENGINE = "neo/core/engine.py"
SCAN_DIRS = ("neo", "tools")

# The channels that call the engine themselves, and the function that hands
# the turn to it from each. Voice is not here: a phone call's turns are web
# turns (POST /api/calls/{id}/turn), so it rides the web entry.
CHANNEL_CALLS = {
    "web": ("neo/web/routes/tasks.py", "_execute_neo_turn"),
    "email": ("neo/channels/email_channel.py", None),
    "slack": ("neo/channels/slack/bot.py", None),
}
ENTRYPOINTS = [
    "neo/web/routes/tasks.py", "neo/web/neo_worker.py", "neo/web/session_worker.py",
    "neo/channels/email_channel.py", "neo/channels/slack/bot.py",
]


def _sources():
    for d in SCAN_DIRS:
        for p in sorted((ROOT / d).rglob("*.py")):
            sp = str(p)
            if any(x in sp for x in ("/tests/", "/.venv/", "/node_modules/", "/_bundled/")):
                continue
            txt = p.read_text(errors="replace")
            if "_sys.modules[__name__] = _canonical" in txt:
                continue  # an E2 alias stub, not code
            yield p.relative_to(ROOT).as_posix(), txt


def _calls_named(tree: ast.AST, names: set[str]) -> list[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
            if name in names:
                out.append(node)
    return out


# --- 1. one constructor --------------------------------------------------------

def test_only_the_engine_constructs_claude_agent_options():
    offenders = []
    for rel, txt in _sources():
        if rel == ENGINE or "ClaudeAgentOptions(" not in txt:
            continue
        tree = ast.parse(txt)
        if _calls_named(tree, {"ClaudeAgentOptions"}):
            offenders.append(rel)
    assert not offenders, (
        "ClaudeAgentOptions is built in neo/core/engine.py and nowhere else — "
        f"a second shape is how the web session drifted from the runner: {offenders}")


def test_no_channel_entrypoint_imports_the_sdk_directly():
    offenders = []
    for rel in ENTRYPOINTS:
        tree = ast.parse((ROOT / rel).read_text())
        for node in ast.walk(tree):
            mod = None
            if isinstance(node, ast.Import):
                mod = next((a.name for a in node.names if a.name.startswith("claude_agent_sdk")), None)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module if (node.module or "").startswith("claude_agent_sdk") else None
            if mod:
                offenders.append(f"{rel}: {mod}")
    assert not offenders, f"entrypoints reach Claude only through the engine: {offenders}"


# --- 2. every channel hands the turn to runner.run with the same contract ----

def _run_calls(rel: str, within: str | None) -> list[ast.Call]:
    tree = ast.parse((ROOT / rel).read_text())
    scope: ast.AST = tree
    if within:
        scope = next(n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef) and n.name == within)
    calls = []
    for c in _calls_named(scope, {"run", "run_claude"}):
        f = c.func
        # runner.run(...) / run_claude(...) / run(...) — never e.g. subprocess.run
        if isinstance(f, ast.Attribute) and getattr(f.value, "id", None) != "runner":
            continue
        kw = {k.arg for k in c.keywords}
        if "workspace" in kw and "prompt" in kw:
            calls.append(c)
    return calls


@pytest.mark.parametrize("channel", sorted(CHANNEL_CALLS))
def test_each_channel_passes_the_engine_what_the_guard_needs(channel):
    """The workspace guard (runner._install_self_mod_guard, the ONE choke
    point) resolves WHO asked from ``requester_email`` or from the task row
    behind ``task_number``. A call that passes neither runs unguarded with
    primary-user semantics — the self-modification hole."""
    from neo.core import runner
    rel, within = CHANNEL_CALLS[channel]
    calls = _run_calls(rel, within)
    assert calls, f"{channel}: no runner.run(...) call found in {rel}"
    allowed = set(inspect.signature(runner.run).parameters)
    for c in calls:
        kw = {k.arg for k in c.keywords}
        assert kw <= allowed, f"{channel} passes kwargs runner.run does not take: {kw - allowed}"
        assert {"prompt", "workspace", "store", "thread_ts"} <= kw, (
            f"{channel}: missing {({'prompt', 'workspace', 'store', 'thread_ts'} - kw)}")
        assert kw & {"task_number", "requester_email"}, (
            f"{channel}: neither task_number nor requester_email — the guard cannot tell who asked")
        assert "system_prompt" not in kw and "options" not in kw, (
            f"{channel}: the engine builds the options; a channel only appends its surface prompt")


def test_the_surface_prompt_rides_the_one_flag_the_engine_translates():
    """Every one-shot surface appends its prompt as
    ``extra_flags=["--append-system-prompt", …]`` — the single flag
    runner._split_system_prompt_from_flags lifts into
    engine.build_claude_options(system_prompt=…) for the SDK backend."""
    seen = {}
    for channel, (rel, within) in CHANNEL_CALLS.items():
        for c in _run_calls(rel, within):
            ef = next((k.value for k in c.keywords if k.arg == "extra_flags"), None)
            if ef is None:
                continue
            if isinstance(ef, ast.List) and ef.elts and isinstance(ef.elts[0], ast.Constant):
                seen[channel] = ef.elts[0].value
            else:
                seen[channel] = "<computed>"  # web composes its flags; checked below
    assert seen["email"] == "--append-system-prompt"
    assert seen["slack"] in ("--append-system-prompt", "<computed>")
    src = (ROOT / "neo/web/routes/tasks.py").read_text()
    assert '"--append-system-prompt"' in src


# --- 3. behavioural: the runner and the session build the same options -------

def _capture_engine(monkeypatch):
    from neo.core import engine
    real = engine.build_claude_options
    seen: list[dict] = []

    def spy(**kw):
        seen.append(dict(kw))
        return real(**kw)

    monkeypatch.setattr(engine, "build_claude_options", spy)
    return seen


def test_runner_and_session_hand_the_engine_the_same_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test")
    monkeypatch.setenv("NEO_MODEL", "claude-test-default")
    from neo.core import runner
    import neo.web.neo_session as es
    seen = _capture_engine(monkeypatch)
    ws = tmp_path / "ws"; ws.mkdir()
    r = runner._build_sdk_options(
        session_uuid=None, resume=False,
        extra_flags=["--append-system-prompt", "SURFACE TEXT"],
        workspace=ws, model=None, task_number=7, requester="a@b.com", store=_NoSeat(),
    )
    s = es._build_options(ws, task_number=7, requester="a@b.com", store=_NoSeat())
    rk, sk = seen
    # same seam, same identity, same workspace; the surface prompt is the
    # ONLY thing a one-shot call adds, and it arrives as system_prompt
    assert rk["workspace"] == sk["workspace"] == ws
    assert rk["task_number"] == sk["task_number"] == 7
    assert rk["requester"] == sk["requester"] == "a@b.com"
    assert rk["system_prompt"] == "SURFACE TEXT" and "system_prompt" not in sk
    assert sk["persistent"] is True and not rk.get("persistent")
    for o in (r, s):
        assert o.cwd == str(ws)
        assert o.permission_mode == "bypassPermissions"
        assert o.env["ECHO_TASK_NUMBER"] == "7" and o.env["ECHO_REQUESTER"] == "a@b.com"
        assert o.model == "claude-test-default"


def test_the_guard_is_installed_from_the_same_resolution_on_both_paths(tmp_path, monkeypatch):
    """neo.core.runner.run's choke point and the session's create both call
    ensure_workspace_guard with the requester turn_requester resolves."""
    from neo.core import runner
    from neo.core import workspace_guard as wg
    calls: list[dict] = []
    monkeypatch.setattr(wg, "ensure_workspace_guard",
                        lambda workspace, **kw: calls.append({"workspace": workspace, **kw}) or True)
    monkeypatch.setattr(wg, "turn_requester", lambda store, task: "who@example.com")

    class _Store:
        def get_task(self, n):
            return {"task_number": n, "owner_email": "owner@example.com"}

    active, who = runner._install_self_mod_guard(
        tmp_path, store=_Store(), task_number=7, requester_email=None)
    assert active and who == "who@example.com"
    assert calls[-1]["requester_email"] == "who@example.com"
    assert calls[-1]["owner_email"] == "owner@example.com"
    # an explicit requester (email: no task row to read) wins and is what the guard gets
    runner._install_self_mod_guard(tmp_path, store=_Store(), task_number=None,
                                   requester_email="mailer@example.com")
    assert calls[-1]["requester_email"] == "mailer@example.com"
    # the session path names the same function with the same keywords
    src = (ROOT / "neo/web/neo_session.py").read_text()
    assert "ensure_workspace_guard(" in src and "requester_email=principal" in src
    assert "turn_requester(store, dict(task))" in src


# --- 4. one card parser, one trailer parser, on every delivering surface ----

def test_every_delivering_surface_uses_the_shared_card_and_trailer_parsers():
    delivering = {
        "neo/web/routes/tasks.py": ("parse_draft_cards", "turn_meta.extract("),
        "neo/web/session_worker.py": (None, "turn_meta.extract("),
        "neo/channels/slack/bot.py": ("parse_draft_cards", "turn_meta.extract("),
        "neo/channels/email_channel.py": ("parse_draft_cards", "turn_meta.extract("),
    }
    for rel, (cards, meta) in delivering.items():
        src = (ROOT / rel).read_text()
        if cards:
            assert cards in src, f"{rel} must parse cards with claude_tools.{cards}"
        assert meta in src, f"{rel} must strip the trailer with neo.web.turn_meta.extract"


def test_email_strips_the_trailer_with_the_shared_parser():
    from neo.channels import email_channel as ec
    from neo.web import turn_meta
    text = "Reply body.\n\n[TOOLS: gmail]\n[SUMMARY: a line]\n[TITLE: A Name]"
    assert ec._strip_turn_meta(text) == turn_meta.extract(text)[0].strip() == "Reply body."
