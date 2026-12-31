"""The two send guards must stop the send (exit 2) whatever the settings file
holds, and must read that file as systemd does for Neo's services.

The failure being prevented: the hooks ran neo.env as a shell script, so an
unquoted ``NAME=two words`` ended them with code 127 before the guard ran.
Claude Code stops a tool only on code 2, so the send went through.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "neo" / "core" / "hooks"
SEND = {
    "email_send": {"tool_name": "mcp__x__send_draft",
                   "tool_input": {"to": "jordan@example.org", "body": "hi"}},
    "shared_post": {"tool_name": "slack_send_message",
                    "tool_input": {"channel": "C0EXAMPLE", "text": "hi"}},
}
GUARDS = sorted(SEND)
# Ends the guard at once with what it was given, so a test sees its settings.
ECHO_GUARD = ("import json, os, sys\n"
              "if __name__ != '__main__': raise ImportError('only a stand-in')\n"
              "print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('T_')}))\n"
              "sys.exit(int(os.environ.get('T_EXIT', '0')))\n")


def _run(guard, tmp_path, hooks=HOOKS, **env):
    base = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NEO_DATA": str(tmp_path / "data")}
    return subprocess.run([str(hooks / f"pretooluse_{guard}.sh")], input=json.dumps(SEND[guard]),
                          capture_output=True, text=True, timeout=60, cwd=tmp_path,
                          env={**base, **env})


@pytest.fixture
def copy(tmp_path):
    """A code tree whose guards only report the settings they were given."""
    hooks = tmp_path / "code" / "neo" / "core" / "hooks"
    shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "neo" / "core" / "paths.py", hooks.parent)
    for g in GUARDS:
        (hooks / f"pretooluse_{g}.py").write_text(ECHO_GUARD)
    return hooks


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("line", [
    "T_A=two words", "T_A=it's", 'T_A="open', "T_A=a;false", "T_A=$(exit 9)", "T_A=$T_UNSET",
    "UID=5", "exit 0", "T_A=(", "T_A=a & b", "T_A=ok"])
def test_no_setting_opens_the_guard(guard, line, tmp_path):
    f = tmp_path / "neo.env"
    f.write_text(line + "\n")
    r = _run(guard, tmp_path, NEO_ENV_FILE=str(f))
    assert r.returncode == 2, r.stderr
    assert "nobody could be asked" in r.stderr   # the guard itself answered


@pytest.mark.parametrize("guard", GUARDS)
def test_nothing_in_the_file_is_run(guard, tmp_path):
    f, mark = tmp_path / "neo.env", tmp_path / "ran"
    f.write_text(f"T_A=$(touch {mark})\nT_B=`touch {mark}`\ntouch {mark}\n")
    assert _run(guard, tmp_path, NEO_ENV_FILE=str(f)).returncode == 2
    assert not mark.exists()


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("kind", ["missing", "folder", "pipe", "closed", "nul", "not-utf8", "noncharacter"])
def test_settings_that_cannot_be_read_stop_the_send(guard, kind, tmp_path, copy):
    f = tmp_path / "neo.env"
    if kind == "folder":
        f.mkdir()
    elif kind == "pipe":
        os.mkfifo(f)
    elif kind == "closed":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        f.write_text("T_A=1\n")
        f.chmod(0)
    elif kind == "nul":
        f.write_bytes(b"T_A=1\0\n")
    elif kind == "not-utf8":
        f.write_bytes(b"T_A=\xff\n")
    elif kind == "noncharacter":
        f.write_text("T_A=\ufffe\n", encoding="utf-8")
    r = _run(guard, tmp_path, copy, NEO_ENV_FILE=str(f))
    assert r.returncode == 2, r.stdout
    assert "blocked" in r.stderr and str(f) in r.stderr


@pytest.mark.parametrize("guard", GUARDS)
def test_a_checkout_without_settings_still_reaches_the_guard(guard, tmp_path, copy):
    r = _run(guard, tmp_path, copy, T_A="from the caller")
    assert (r.returncode, json.loads(r.stdout)) == (0, {"T_A": "from the caller"})


@pytest.mark.parametrize("guard", GUARDS)
def test_a_link_to_nowhere_is_not_a_checkout_without_settings(guard, tmp_path, copy):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "neo.env").symlink_to(tmp_path / "gone")
    r = _run(guard, tmp_path, copy)
    assert r.returncode == 2 and "neo.env" in r.stderr


@pytest.mark.parametrize("guard", GUARDS)
def test_an_interrupted_hook_stops_the_send_and_its_guard(guard, tmp_path, copy):
    pid = tmp_path / "pid"
    (copy / f"pretooluse_{guard}.py").write_text(
        "import os, pathlib, time\n"
        f"p = pathlib.Path({str(pid)!r})\n"
        "p.with_suffix('.t').write_text(str(os.getpid()))\n"
        "p.with_suffix('.t').rename(p)\n"
        "time.sleep(60)\n")
    hook = subprocess.Popen([str(copy / f"pretooluse_{guard}.sh")], cwd=tmp_path,
                            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                            env={"PATH": "/usr/bin:/bin", "NEO_DATA": str(tmp_path / "data")})
    end = time.monotonic() + 30
    while not pid.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert pid.exists()
    hook.send_signal(signal.SIGTERM)
    # The guard holds stderr too and sleeps for 60 s: this returns only if it ended as well.
    _, err = hook.communicate(timeout=30)
    assert hook.returncode == 2 and "interrupted" in err


@pytest.mark.parametrize("guard", GUARDS)
def test_no_python_stops_the_send(guard, tmp_path, copy):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for c in ("bash", "dirname"):
        (bin_ / c).symlink_to(shutil.which(c))
    r = _run(guard, tmp_path, copy, PATH=str(bin_))
    assert r.returncode == 2 and "found no Python" in r.stderr
    (bin_ / "dirname").unlink()
    r = _run(guard, tmp_path, copy, PATH=str(bin_))
    assert r.returncode == 2 and "could not start" in r.stderr


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("how", ["bad-venv", "crash", "syntax", "killed", "no-guard", "no-neo"])
def test_a_guard_that_does_not_start_stops_the_send(guard, how, tmp_path, copy):
    code, script = copy.parents[2], copy / f"pretooluse_{guard}.py"
    if how == "bad-venv":
        py = code / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        py.write_text("#!/nonexistent/python\n")
        py.chmod(0o755)
    elif how == "crash":
        script.write_text("raise RuntimeError('x')\n")
    elif how == "syntax":
        script.write_text("def (\n")
    elif how == "killed":
        script.write_text("import os\nos.kill(os.getpid(), 9)\n")
    elif how == "no-guard":
        script.unlink()
    elif how == "no-neo":
        (copy.parent / "paths.py").unlink()
    r = _run(guard, tmp_path, copy)
    assert r.returncode == 2 and r.stderr.strip()


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("code", [0, 2])
def test_the_guards_own_answer_is_kept(guard, code, tmp_path, copy):
    assert _run(guard, tmp_path, copy, T_EXIT=str(code)).returncode == code


# Expected values are systemd 255's own (load_env_file + strv_env_clean).
AS_SYSTEMD = [
    ("T_A=two words", {"T_A": "two words"}),
    ("  T_A = x y \t", {"T_A": "x y"}),
    ("T_A='two  words '", {"T_A": "two  words "}),
    ('T_A="a" b', {"T_A": "ab"}),
    ("T_A='a'\"b\"", {"T_A": "ab"}),
    ("T_A=a'b'", {"T_A": "a'b'"}),
    ("T_A=it's", {"T_A": "it's"}),
    (r'T_A="q\" s\\ d\$ n\n"', {"T_A": r'q" s\ d$ n\n'}),
    (r"T_A='a\'", {"T_A": "a\\"}),
    (r"T_A=a\b\\c\ ", {"T_A": r"ab\c "}),
    ("T_A=one\\\ntwo\nT_B=1", {"T_A": "onetwo", "T_B": "1"}),
    ('T_A="one\\\ntwo"', {"T_A": "onetwo"}),
    ("T_A='one\nT_B=two'\nT_C=3", {"T_A": "one\nT_B=two", "T_C": "3"}),
    ('T_A="open\nT_B=1\n', {"T_A": "open\nT_B=1\n"}),
    ("T_A=a # b", {"T_A": "a # b"}),
    ("# T_A=1\n ; T_B=2\nT_C=#3", {"T_C": "#3"}),
    ("# note \\\nT_A=1", {"T_A": "1"}),
    ("export T_A=1\nT B=2\n9T=3\nT_C", {}),
    ("T_A=1\rT_B=2\r\n", {"T_A": "1", "T_B": "2"}),
    ("T_A=1\nT_A=2\nT_B=", {"T_A": "2", "T_B": ""}),
    ("T_A=a\fb\nT_B=é", {"T_A": "a\fb", "T_B": "é"}),
    ("T_A=$HOME `x` $(y)", {"T_A": "$HOME `x` $(y)"}),
]


@pytest.mark.parametrize("text,want", AS_SYSTEMD)
def test_values_are_the_ones_systemd_gives(text, want, tmp_path, copy):
    f = tmp_path / "neo.env"
    f.write_bytes(text.encode())
    r = _run("email_send", tmp_path, copy, NEO_ENV_FILE=str(f))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == want


def test_the_file_wins_over_the_callers_environment(tmp_path, copy):
    f = tmp_path / "neo.env"
    f.write_text("T_A=file\n")
    r = _run("shared_post", tmp_path, copy, NEO_ENV_FILE=str(f), T_A="caller", T_B="caller")
    assert json.loads(r.stdout) == {"T_A": "file", "T_B": "caller"}


@pytest.mark.parametrize("guard", GUARDS)
def test_a_setting_does_not_choose_the_python_that_runs_the_guard(guard, tmp_path, copy):
    fake = tmp_path / "own" / ".venv" / "bin"
    fake.mkdir(parents=True)
    (fake / "python").write_text("#!/bin/sh\nexit 0\n")
    (fake / "python").chmod(0o755)
    r = _run(guard, tmp_path, copy, NEO_HOME=str(tmp_path / "own"), T_EXIT="2")
    assert r.returncode == 2


def test_a_reading_tool_runs_with_settings_that_cannot_be_read(tmp_path, monkeypatch):
    from neo.core.hooks import run_guard
    monkeypatch.setenv("NEO_ENV_FILE", str(tmp_path / "missing"))
    for tool, want in (("list_comments", 0), ("get_events", 0), ("add_comment", 2), ("send_email", 2)):
        raw = json.dumps({"tool_name": f"mcp__example__{tool}", "tool_input": {}}).encode()
        monkeypatch.setattr(run_guard.sys, "stdin", type("In", (), {"buffer": io.BytesIO(raw)}))
        assert run_guard.main(["pretooluse_email_send.py"]) == want, tool
