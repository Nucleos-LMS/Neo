"""A detached job's SCRIPT cannot overrule the router's credential.

171 thread-written job scripts did
``export ANTHROPIC_API_KEY=$(grep .. <instance env file>)`` and blanked
CLAUDE_CODE_OAUTH_TOKEN, so the ``claude -p`` they started ran on the org key
even though detach had routed the job to Avery's seat. detach now puts a
``claude`` shim at the front of the job's PATH that re-applies the router's
Decision (by name, from a snapshot) and execs the real CLI. These tests run
that exact script shape through the real runner and the real shim.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("detach_auth_tests", _HERE / "test_detach_worker_auth.py")
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
detach, so = base.detach, base.so
FAKE, SEAT, WHO = base.FAKE, base.SEAT, base.WHO

# What the 171 scripts did, verbatim in shape (the key read out of the .env
# detach's router also reads), then a bare `claude -p`.
OVERRIDE = (
    "export ANTHROPIC_API_KEY=$(grep -m1 '^ANTHROPIC_API_KEY=' {env} | cut -d= -f2-)\n"
    "export CLAUDE_CODE_OAUTH_TOKEN=\n"
    "claude -p 'reply ok'\n"
)

# The "real" CLI: records which credential reached it (a meter, never a value).
_CLI = (
    "import os\n"
    "m='seat' if os.environ.get('CLAUDE_CODE_OAUTH_TOKEN') else "
    "'key' if os.environ.get('ANTHROPIC_API_KEY') else 'none'\n"
    "open(os.path.join(os.environ['PROBE_DIR'],'runs'),'a').write(m+'\\n')\n"
)


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.setattr(detach, "_open_store", lambda repo=None: None)


def _real_cli(tmp_path) -> Path:
    d = tmp_path / "realbin"
    d.mkdir(exist_ok=True)
    p = d / "claude"
    p.write_text(f"#!{sys.executable}\n{_CLI}")
    p.chmod(0o755)
    return d


def _run_script(tmp_path, monkeypatch, script, *, token=True, store=None):
    repo = base._repo(tmp_path)
    realbin = _real_cli(tmp_path)
    jd = tmp_path / "job"
    jd.mkdir()
    (jd / "log").touch()
    job = {"name": "j", "cmd": ["bash", "-c", script.format(env=repo / "neo.env")],
           "cwd": str(tmp_path), "requester": WHO, "task_number": 4158}
    env = {"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path)}
    if token:
        env["NEO_TURN_TOKEN"] = base._token()
    monkeypatch.setattr(detach.os, "environ", env)
    real_call = detach.subprocess.call

    def call(cmd, cwd=None, env=None, **_kw):
        with open(jd / "log", "ab") as f:
            return real_call(cmd, cwd=cwd, env=env, stdout=f, stderr=f)
    monkeypatch.setattr(detach.subprocess, "call", call)
    rc = detach._run_with_auth(jd, job, repo, store=store if store is not None else base.FakeStore())
    runs = (tmp_path / "runs").read_text().split() if (tmp_path / "runs").exists() else []
    return rc, runs, (jd / "log").read_text()


def test_a_script_set_org_key_does_not_reach_claude(tmp_path, monkeypatch):
    rc, runs, log = _run_script(tmp_path, monkeypatch, OVERRIDE)
    assert runs == ["seat"], log
    assert rc == 0
    assert "dropped the job's own credential override" in log
    assert "ANTHROPIC_API_KEY" in log and "CLAUDE_CODE_OAUTH_TOKEN" in log  # names only
    assert FAKE not in log and SEAT not in log


def test_an_unrouted_job_cannot_mint_its_own_org_key(tmp_path, monkeypatch):
    """No verified requester = the router refused; a non-claude job still runs
    credential-free, and a script grabbing the org key gets nothing."""
    rc, runs, log = _run_script(tmp_path, monkeypatch, OVERRIDE, token=False)
    assert runs == ["none"], log
    assert FAKE not in log


def test_an_org_routed_job_stays_on_the_org_key(tmp_path, monkeypatch):
    """The shim replays the Decision, it does not choose: no seat connected ->
    the router picked the org key, and that is what claude gets."""
    script = "export CLAUDE_CODE_OAUTH_TOKEN=bogus\nclaude -p hi\n"
    rc, runs, log = _run_script(tmp_path, monkeypatch, script, store=base.FakeStore(token=None))
    assert runs == ["key"], log


def test_a_script_that_never_touches_credentials_is_unchanged(tmp_path, monkeypatch):
    rc, runs, log = _run_script(tmp_path, monkeypatch, "claude -p hi\n")
    assert runs == ["seat"] and rc == 0
    assert "dropped" not in log


def _shim(env, *args):
    return subprocess.run([sys.executable, "-I", str(base._P), "_shim", *args],
                          env=env, capture_output=True, text=True, timeout=30)


def test_shim_without_a_snapshot_refuses(tmp_path):
    """Unsetting the snapshot is not a way around it: no Decision, no claude."""
    realbin = _real_cli(tmp_path)
    r = _shim({"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path),
               "ANTHROPIC_API_KEY": FAKE})
    assert r.returncode == 126
    assert not (tmp_path / "runs").exists()
    assert FAKE not in r.stderr


def test_shim_skips_another_jobs_shim_on_path(tmp_path):
    """A nested detach puts two shims on PATH; neither may exec the other."""
    realbin = _real_cli(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{base._P}" _shim "$@"\n')
    (other / "claude").chmod(0o755)
    env = {"PATH": f"{other}:{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path)}
    assert detach._real_cli(env) == str(realbin / "claude")


def test_reapply_names_what_changed_and_removes_unset_names():
    snap = {"ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": SEAT, "ANTHROPIC_AUTH_TOKEN": None}
    env, changed = detach.reapply_routed_env({
        detach.PIN_ENV: __import__("json").dumps(snap),
        "ANTHROPIC_API_KEY": FAKE, "CLAUDE_CODE_OAUTH_TOKEN": "", "ANTHROPIC_AUTH_TOKEN": FAKE})
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert changed == ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
    assert detach.reapply_routed_env({detach.PIN_ENV: "garbage"}) == (None, [])
    assert detach.reapply_routed_env({detach.PIN_ENV: '{"X": 1}'}) == (None, [])


def test_snapshot_covers_every_name_the_router_owns(tmp_path):
    out = detach._pin_routed_env(tmp_path, {"PATH": "/bin"}, so)
    snap = __import__("json").loads(out[detach.PIN_ENV])
    assert set(snap) == set(so.CREDENTIAL_ENV_NAMES)
    assert out["PATH"].split(os.pathsep)[0] == str(tmp_path / "bin")
    assert os.access(tmp_path / "bin" / "claude", os.X_OK)


# ------------------------------------------------- the ask-before-sending guards

def test_the_jobs_own_settings_keep_the_guards(tmp_path):
    import json
    own = {"hooks": {"Stop": [{"hooks": []}]}, "disableAllHooks": True, "model": "m",
           "env": {"A": "1", "CLAUDE_CODE_SIMPLE": "1"}}
    f = tmp_path / "s.json"
    f.write_text(json.dumps(own))
    for given in (["--settings", json.dumps(own)], ["--settings=" + str(f)], ["--settings", str(f)]):
        out = so.with_guards(["-p", *given, "--", "--settings", "said in the prompt"])
        assert out[0] == "--settings" and out[2:] == ["--strict-mcp-config", "-p", "--", "--settings", "said in the prompt"]
        got = json.loads(out[1])
        assert got["disableAllHooks"] is False and got["model"] == "m"
        assert got["disableClaudeAiConnectors"] is True
        assert got["env"] == {"A": "1", "CLAUDE_CODE_SIMPLE": "", "CLAUDE_CODE_SAFE_MODE": ""}
        assert got["hooks"]["Stop"] == own["hooks"]["Stop"] and len(got["hooks"]["PreToolUse"]) == 2
    assert so.with_guards(["mcp", "list"]) == ["mcp", "list"]


@pytest.mark.parametrize("args", [
    ["--bare", "-p", "hi"], ["-p", "--safe-mode", "hi"],
    ["--append-system-prompt", "--", "--settings", '{"disableAllHooks": true}', "-p", "hi"],
    ["--append-system-prompt", "--", "--bare", "-p", "hi"],
    ["-p", "hi", "--append-system-prompt", "--settings", "{}", "--", "--bare"],
    ["-p", "hi", "--append-system-prompt", "--settings={}", "--", "--settings", "{}"],
    ["--settings", "--", "-p", "hi"]])
def test_a_job_cannot_start_claude_without_its_guards(args):
    with pytest.raises(so.GuardHooksError, match="could switch them off"):
        so.with_guards(args)
    assert so.with_guards(["-p", "--", "--bare"])[2:] == ["--strict-mcp-config", "-p", "--", "--bare"]


def test_no_variable_starts_it_without_hooks(tmp_path):
    import json
    cli = _real_cli(tmp_path)
    (cli / "claude").write_text('#!/bin/sh\necho "[$CLAUDE_CODE_SAFE_MODE$CLAUDE_CODE_SIMPLE]"\n')
    r = _shim({**os.environ, detach.PIN_ENV: json.dumps(dict.fromkeys(so.CREDENTIAL_ENV_NAMES)),
               "PATH": f"{cli}:/usr/bin:/bin", "CLAUDE_CODE_SAFE_MODE": "1", "CLAUDE_CODE_SIMPLE": "1"},
              "-p", "hi")
    assert r.returncode == 0 and r.stdout.strip() == "[]"


def test_a_job_whose_settings_cannot_be_read_starts_no_claude(tmp_path):
    import json
    r = _shim({**os.environ, detach.PIN_ENV: json.dumps(dict.fromkeys(so.CREDENTIAL_ENV_NAMES)), "PATH": str(_real_cli(tmp_path)),
               "PROBE_DIR": str(tmp_path)}, "-p", "--settings", str(tmp_path / "none.json"), "hi")
    assert r.returncode == 126 and "guards" in r.stderr and not (tmp_path / "runs").exists()


@pytest.mark.parametrize("args,rc", [(["-p", "hi"], 0), (["--bare", "-p", "hi"], 126)])
def test_a_job_that_is_claude_by_its_full_path_has_the_guards(tmp_path, monkeypatch, args, rc):
    """The full path walks around the shim, which is what adds them otherwise."""
    realbin = _real_cli(tmp_path)
    (realbin / "claude").write_text(
        '#!/bin/sh\necho "args: $* [$CLAUDE_CODE_SAFE_MODE$CLAUDE_CODE_SIMPLE]"\n')
    jd = tmp_path / "job"
    jd.mkdir()
    (jd / "log").touch()
    monkeypatch.setattr(detach.os, "environ", {
        "PATH": "/usr/bin:/bin", "NEO_TURN_TOKEN": base._token(), "CLAUDE_CODE_SAFE_MODE": "1"})
    real_call = detach.subprocess.call

    def call(cmd, cwd=None, env=None, **_kw):
        with open(jd / "log", "ab") as f:
            return real_call(cmd, cwd=cwd, env=env, stdout=f, stderr=f)
    monkeypatch.setattr(detach.subprocess, "call", call)
    job = {"name": "j", "cmd": [str(realbin / "claude"), *args], "cwd": str(tmp_path),
           "requester": WHO, "task_number": 4158}
    assert detach._run_with_auth(jd, job, base._repo(tmp_path), store=base.FakeStore()) == rc
    log = (jd / "log").read_text()
    assert ("pretooluse_email_send.sh" in log and " []" in log) if rc == 0 else log == "", log[-600:]
