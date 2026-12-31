"""A turn cannot reach a key that sends: the parts turn_user does not cover.

* files the service writes in a folder the turn can change (safe_files);
* turns on other AI models, whose tool loop runs inside the service: each tool
  call must run as the requester's own account.

Everything here is invented and lives in tmp_path.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import agent_loop, safe_files  # noqa: E402
from neo.core import turn_user as tu  # noqa: E402


# --- safe_files ---------------------------------------------------------------

@pytest.fixture
def ws(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "service").mkdir()
    (tmp_path / "service" / "token.json").write_text('{"key": "INVENTED"}')
    return tmp_path / "ws"


def test_a_planted_link_is_replaced_not_written_through(ws):
    key = ws.parent / "service" / "token.json"
    (ws / "CLAUDE.md").symlink_to(key)
    safe_files.write_text(ws, "CLAUDE.md", "prompt")
    assert key.read_text() == '{"key": "INVENTED"}'
    assert not (ws / "CLAUDE.md").is_symlink() and (ws / "CLAUDE.md").read_text() == "prompt"


def test_a_planted_folder_link_is_set_aside(ws):
    (ws / ".claude").symlink_to(ws.parent / "service")
    safe_files.write_text(ws, ".claude/token.json", "{}")
    assert "INVENTED" in (ws.parent / "service" / "token.json").read_text()
    assert (ws / ".claude" / "token.json").read_text() == "{}"


def test_reading_and_removing_never_follow_a_link(ws):
    key = ws.parent / "service" / "token.json"
    (ws / "a").symlink_to(key)
    os.link(key, ws / "b")
    (ws / "d").symlink_to(ws.parent / "service")
    for rel in ("a", "b", "d/token.json"):
        with pytest.raises(OSError):
            safe_files.read_own_text(ws, rel)
    safe_files.remove(ws, "a")
    safe_files.remove(ws, "d/token.json")
    os.utime(key, (1, 1))
    safe_files.remove_older(ws, "d", time.time())
    assert key.exists() and not (ws / "a").is_symlink()
    with pytest.raises(ValueError):
        safe_files.write_text(ws, "../service/token.json", "x")


def test_a_log_is_a_new_file_and_a_later_swap_changes_nothing(ws):
    key = ws.parent / "service" / "token.json"
    (ws / "run.log").symlink_to(key)
    out, reader = safe_files.new_log(ws, "run.log")
    (ws / "run.log").unlink()
    (ws / "run.log").symlink_to(key)
    out.write("line\n")
    out.flush()
    assert reader.read() == "line\n" and "INVENTED" in key.read_text()
    out.close(), reader.close()


# --- other AI models ----------------------------------------------------------

@pytest.fixture
def account(ws, monkeypatch):
    """The env of an isolated turn, with a wrapper that only skips sudo."""
    wrapper = ws.parent / "wrapper.sh"
    wrapper.write_text(f'#!/bin/sh\necho called >> "{ws.parent}/calls"\n'
                       f'exec "{ROOT}/tools/turn_exec.sh" --inner "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setattr(tu, "WRAPPER", wrapper)
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", tu.ENV_RUN_AS: "neo-turn-01",
            tu.ENV_CLI: sys.executable, tu.ENV_HOME: str(ws / ".home"), "MARK": "turn"}


def _calls(ws):
    p = ws.parent / "calls"
    return len(p.read_text().split()) if p.exists() else 0


def test_every_tool_call_of_an_isolated_turn_leaves_the_service(ws, account, monkeypatch):
    monkeypatch.setattr(agent_loop, "_do_tool",
                        lambda *a, **k: pytest.fail("a tool ran inside the service"))
    state = {"reads": {}}
    run = lambda name, args: agent_loop._run_tool(  # noqa: E731
        name, args, workspace=ws, env=account, state=state)
    assert "exit=0\nturn" in run("bash", {"command": "echo $MARK"})
    assert "error" not in run("write_file", {"path": "f.txt", "content": "one\n"})
    assert "one" in run("read_file", {"path": "f.txt"})
    assert "error" not in run("edit_file", {"path": "f.txt", "old_string": "one", "new_string": "two"})
    assert (ws / "f.txt").read_text() == "two\n" and state["reads"]
    assert "f.txt" in run("grep", {"pattern": "two"})
    assert "f.txt" in run("glob", {"pattern": "*.txt"})
    assert _calls(ws) == 6


def test_a_tool_that_cannot_start_is_an_error_not_a_run_as_the_service(ws, account, monkeypatch):
    monkeypatch.setattr(tu, "WRAPPER", ws / "missing")
    assert agent_loop._run_tool("bash", {"command": "echo hi"}, workspace=ws,
                                env=account).startswith("error: the tool could not start")
    monkeypatch.setattr(tu, "WRAPPER", Path("/bin/false"))
    assert "did not run" in agent_loop._run_tool("bash", {"command": "echo hi"}, workspace=ws, env=account)


def test_no_account_means_no_turn_on_another_model(ws, monkeypatch):
    from neo.core import providers
    monkeypatch.setattr(providers, "credential", lambda *a, **k: "k")
    monkeypatch.setattr(providers, "usable", lambda k: True)
    monkeypatch.setattr(agent_loop, "_turn_env", lambda *a, **k: {})
    monkeypatch.setattr(agent_loop, "_chat_step", lambda *a, **k: pytest.fail("the turn ran"))

    def refuse(*a, **k):
        raise tu.TurnUserUnavailable("no accounts")
    monkeypatch.setattr(tu, "apply_tools", refuse)
    model = next(iter(providers.MODELS)) if hasattr(providers, "MODELS") else "openai/gpt-x"
    r = agent_loop._run_tool_loop(
        providers, model=model, system_prompt="s", context_prompt="c", workspace=ws,
        on_partial=None, timeout_sec=5, user="a@example.com", store=None, task_number=1,
        policy=agent_loop.OPEN, ckpt_key=None, ckpt_path=None)
    assert "turn refused: no accounts" in (r.error or "")


def test_a_planted_checkpoint_is_neither_read_nor_written_through(ws):
    path = agent_loop._checkpoint_path(ws, "k" * 40)
    victim = ws.parent / "service"
    path.parent.symlink_to(victim)
    agent_loop._write_checkpoint(path, {"v": 1})
    assert [p.name for p in victim.iterdir()] == ["token.json"]
    path.unlink()
    path.symlink_to(victim / "token.json")
    assert agent_loop._load_checkpoint(path, "k" * 40) is None
