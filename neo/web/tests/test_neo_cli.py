"""The `neo` entrypoint (bin/neo → tools/neo_cli.py).

What Avery sees in the live status line is the command text a turn runs, so
Neo's own tools are spelled `neo store search ...` instead of
`cd <code dir> && <venv python> tools/neo_turn_store.py ...`.
These tests pin: every sub reaches its tool with argv intact, from any cwd
and through a symlink; the caller's cwd and env (the turn token) pass
through; unknown subs exit 2; the turn env puts bin/ on PATH; and the prompt
snippets use the new spelling.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load_cli():
    spec = importlib.util.spec_from_file_location("_neo_cli_t", ROOT / "tools" / "neo_cli.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CLI = _load_cli()

PY_STUB = """import json, os, sys
print(json.dumps({"tool": os.path.basename(__file__), "argv": sys.argv[1:],
                  "cwd": os.getcwd(), "token": os.environ.get("NEO_TURN_TOKEN")}))
"""
SH_STUB = """#!/usr/bin/env bash
# stub diag header line
python3 -c 'import json,os,sys; print(json.dumps({"tool": "neo_diag.sh", "argv": sys.argv[1:], "cwd": os.getcwd(), "token": os.environ.get("NEO_TURN_TOKEN")}))' "$@"
"""


@pytest.fixture()
def fake_repo(tmp_path):
    """A copy of bin/neo + tools/neo_cli.py with every target tool a stub that
    reports the argv/cwd/env it was given. No venv → python3."""
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "tools").mkdir()
    shutil.copy2(ROOT / "bin" / "neo", repo / "bin" / "neo")
    shutil.copy2(ROOT / "tools" / "neo_cli.py", repo / "tools" / "neo_cli.py")
    for _sub, (rel, kind, _) in CLI.SUBS.items():
        (repo / rel).write_text(SH_STUB if kind == "bash" else PY_STUB)
    return repo


def _run(neo: Path, *args, cwd: Path, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN")}
    env.update(env_extra or {})
    return subprocess.run([str(neo), *args], cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=30)


def test_shim_is_executable_and_dispatches_through_neo_cli():
    shim = ROOT / "bin" / "neo"
    assert os.access(shim, os.X_OK)
    assert "tools/neo_cli.py" in shim.read_text()


def test_v1_subcommand_table_is_complete():
    want = {"store": "neo_turn_store.py", "skill": "skill.py", "detach": "detach.py",
            "remind": "neo_remind.py", "diag": "neo_diag.sh", "drift": "tree_drift.py",
            "promote": "neo_promote.py", "app": "app_run.py"}
    for sub, tool in want.items():
        assert sub in CLI.SUBS, sub
        assert CLI.SUBS[sub][0] == f"tools/{tool}"
        assert (ROOT / CLI.SUBS[sub][0]).exists(), sub


@pytest.mark.parametrize("sub", sorted(CLI.SUBS))
def test_each_sub_reaches_its_tool_with_argv_intact(fake_repo, tmp_path, sub):
    elsewhere = tmp_path / "some" / "workspace"
    elsewhere.mkdir(parents=True)
    args = ["search", "project x", "--limit", "3", "--x=a b", "--", "echo", "$HOME"]
    r = _run(fake_repo / "bin" / "neo", sub, *args, cwd=elsewhere,
             env_extra={"NEO_TURN_TOKEN": "tok-123"})
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["tool"] == Path(CLI.SUBS[sub][0]).name
    assert got["argv"] == args
    # the caller's cwd is kept: detach anchors its job dir on it
    assert Path(got["cwd"]).resolve() == elsewhere.resolve()
    assert got["token"] == "tok-123"


def test_works_from_any_cwd_and_through_a_symlink(fake_repo, tmp_path):
    link_dir = tmp_path / "usr_local_bin"
    link_dir.mkdir()
    (link_dir / "neo").symlink_to(fake_repo / "bin" / "neo")
    for cwd in (Path("/"), tmp_path, link_dir):
        r = _run(link_dir / "neo", "store", "task", "42", cwd=cwd)
        assert r.returncode == 0, (cwd, r.stderr)
        got = json.loads(r.stdout)
        assert got["tool"] == "neo_turn_store.py" and got["argv"] == ["task", "42"]


def test_bare_and_help_list_every_sub(fake_repo, tmp_path):
    for args in ((), ("help",), ("--help",)):
        r = _run(fake_repo / "bin" / "neo", *args, cwd=tmp_path)
        assert r.returncode == 0
        for sub in CLI.SUBS:
            assert f"neo {sub}" in r.stdout


def test_unknown_sub_exits_2_with_the_listing(fake_repo, tmp_path):
    r = _run(fake_repo / "bin" / "neo", "bogus", "x", cwd=tmp_path)
    assert r.returncode == 2
    assert "unknown command 'bogus'" in r.stderr
    assert "neo store" in r.stderr
    assert r.stdout == ""


def test_shell_tool_help_does_not_run_the_tool(fake_repo, tmp_path):
    """neo_diag.sh takes no options: `neo diag --help` must print its header,
    not gather a whole production report."""
    r = _run(fake_repo / "bin" / "neo", "diag", "--help", cwd=tmp_path)
    assert r.returncode == 0
    assert "usage: neo diag" in r.stdout and "stub diag header line" in r.stdout
    assert '"tool"' not in r.stdout


@pytest.mark.parametrize("sub", sorted(s for s in CLI.SUBS if CLI.SUBS[s][1] != "bash"))
def test_real_tools_answer_help(sub, tmp_path):
    """`neo <sub> --help` against the REAL tools in this tree (argparse help
    exits before any store or DB is touched)."""
    env = {k: v for k, v in os.environ.items() if k not in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN")}
    r = subprocess.run([str(ROOT / "bin" / "neo"), sub, "--help"], cwd=str(tmp_path),
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "usage:" in r.stdout


def test_dispatcher_imports_nothing_from_neo():
    """Dispatch must run under any turn account: stdlib only, no store."""
    src = (ROOT / "tools" / "neo_cli.py").read_text()
    assert "import neo" not in src and "from neo" not in src
    assert "state.db" not in src.replace("opens state.db", "")


# ------------------------------------------------------------------ PATH

def test_turn_env_puts_neo_bin_first_on_path(monkeypatch):
    from neo.core import engine
    assert Path(engine.NEO_BIN_DIR, "neo") == ROOT / "bin" / "neo"
    out = engine.with_neo_bin({"PATH": f"/usr/bin:{engine.NEO_BIN_DIR}:/bin"})
    assert out["PATH"].split(os.pathsep) == [engine.NEO_BIN_DIR, "/usr/bin", "/bin"]
    monkeypatch.setenv("PATH", "/opt/x:/usr/bin")
    assert engine.with_neo_bin({})["PATH"] == f"{engine.NEO_BIN_DIR}:/opt/x:/usr/bin"


def test_turn_env_builder_applies_it(monkeypatch):
    from neo.core import engine
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_TOKEN", raising=False)
    env = engine._turn_env(requester=None, store=None, system_job="triage", task_number=None)
    assert env["PATH"].split(os.pathsep)[0] == engine.NEO_BIN_DIR


def test_turn_exec_reprepends_bin_after_sudo():
    src = (ROOT / "tools" / "turn_exec.sh").read_text()
    inner = src.split('if [ "${1:-}" = "--inner" ]; then', 1)[1].split("\nfi", 1)[0]
    assert "/../bin" in inner and 'export PATH="$NEO_BIN:' in inner


# --------------------------------------------------------------- prompts

def _old_spelling() -> str:
    from neo.core import paths
    return f"cd {paths.deployed_path()} && {paths.venv_cmd()}"


def test_prompt_snippets_use_neo_spelling():
    from neo.core import shared_prompts as sp
    from neo.core import runner
    prior = sp.PRIOR_WORK_POLICY_TEMPLATE
    assert 'neo store search "project x"' in prior
    assert "neo store messages 12" in prior
    assert str(ROOT / "bin" / "neo") in prior  # the no-PATH fallback, resolved
    assert "<<NEO_CLI>>" not in prior
    assert "neo remind set --text" in sp.REMINDERS_POLICY
    assert "neo remind list" in sp.REMINDERS_POLICY and "neo remind cancel <id>" in sp.REMINDERS_POLICY
    assert "neo skill save <topic>" in sp.SKILL_AUTHORING_POLICY
    assert "neo continuation register" in runner._WRAPUP_MESSAGE
    assert "neo detach launch" in runner._WRAPUP_MESSAGE
    for name, text in (("PRIOR_WORK", prior), ("REMINDERS", sp.REMINDERS_POLICY),
                       ("SKILL_AUTHORING", sp.SKILL_AUTHORING_POLICY),
                       ("WRAPUP", runner._WRAPUP_MESSAGE)):
        assert _old_spelling() not in text, name
        assert "tools/neo_turn_store.py" not in text and "tools/detach.py" not in text, name
    cards = ROOT / "neo" / "core" / "cards"
    assert "neo store search" in (cards / "thread.md").read_text()
    assert "neo app <slug> --task" in (cards / "apps.md").read_text()
    assert "neo promote --branch" in (cards / "selfmod.md").read_text()
    for md in ("thread.md", "apps.md", "selfmod.md"):
        t = (cards / md).read_text()
        assert "tools/app_run.py" not in t and "tools/neo_turn_store.py" not in t, md
        assert "tools/neo_promote.py" not in t, md


def test_skill_index_read_command_uses_neo():
    from neo.core import skills_loader
    s = skills_loader.Skill.__new__(skills_loader.Skill)
    s.origin, s.name, s.scope, s.user = "db", "email", "user", "avery@org7.example"
    assert s.read_command() == "neo skill read email --user avery"


# ---------------------------------------------------------------- remind

def _load_remind(monkeypatch, calls):
    spec = importlib.util.spec_from_file_location("_neo_remind_t", ROOT / "tools" / "neo_remind.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    import types
    ets = types.ModuleType("neo_turn_store")

    class NotATurn(RuntimeError):
        pass
    ets.NotATurn = NotATurn
    ets.principal = lambda: {"requester": "ann@example.com", "task_number": 77}
    ets.turn_store = lambda: "STORE"
    monkeypatch.setitem(sys.modules, "neo_turn_store", ets)
    from neo.core import reminders
    monkeypatch.setattr(reminders, "schedule", lambda s, **kw: calls.append(("schedule", s, kw)) or {"id": 1})
    monkeypatch.setattr(reminders, "upcoming", lambda s, who, limit=50: calls.append(("upcoming", s, who, limit)) or [])
    monkeypatch.setattr(reminders, "cancel", lambda s, rid, user_email=None: calls.append(("cancel", s, rid, user_email)) or True)
    return mod


def test_remind_set_maps_flags_to_the_engine(monkeypatch, capsys):
    calls: list = []
    mod = _load_remind(monkeypatch, calls)
    monkeypatch.setenv("ECHO_TASK_NUMBER", "3051")
    assert mod.main(["set", "--text", "Call Acme", "--at", "2026-09-25T11:00:00",
                     "--repeat", "weekdays", "--tz", "Asia/Tokyo", "--audience", "agent"]) == 0
    op, store, kw = calls[0]
    assert (op, store) == ("schedule", "STORE")
    assert kw == {"user_email": "ann@example.com", "text": "Call Acme",
                  "when_local": "2026-09-25T11:00:00", "tz": "Asia/Tokyo",
                  "repeat": "weekdays", "task_number": 3051, "audience": "agent"}
    assert json.loads(capsys.readouterr().out) == {"id": 1}


def test_remind_task_defaults_to_token_then_explicit_wins(monkeypatch):
    calls: list = []
    mod = _load_remind(monkeypatch, calls)
    monkeypatch.delenv("ECHO_TASK_NUMBER", raising=False)
    mod.main(["set", "--text", "x", "--at", "2026-09-25T11:00:00"])
    assert calls[-1][2]["task_number"] == 77 and calls[-1][2]["audience"] == "user"
    mod.main(["set", "--text", "x", "--at", "2026-09-25T11:00:00", "--task", "9"])
    assert calls[-1][2]["task_number"] == 9


def test_remind_list_and_cancel_are_the_requesters(monkeypatch):
    calls: list = []
    mod = _load_remind(monkeypatch, calls)
    mod.main(["list"])
    mod.main(["cancel", "12"])
    assert calls == [("upcoming", "STORE", "ann@example.com", 50),
                     ("cancel", "STORE", 12, "ann@example.com")]
