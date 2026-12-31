"""G2 step 5 — coding engines as sandboxed subcontractors (neo/core/engines.py).

Pins the properties the design rests on: the engine works on a private clone,
inside the app sandbox, with egress only to its model API and a key-only env;
the ONLY thing that comes back is a patch; and guarded turns are never offered
the tool (nor can they call it).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "neo" / "domain"))

from neo.core import agent_loop, engines  # noqa: E402


def _git(cwd, *a):
    return subprocess.run(["git", "-c", "safe.directory=*", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "app.py").write_text("def add(a, b):\n    return a - b\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


@pytest.fixture
def armed(tmp_path, monkeypatch):
    monkeypatch.setattr(engines, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(engines, "_api_key", lambda eng, user: "sk-test-KEY")
    # Claude's credential comes from THE router: org key, no seat, no DB.
    from neo.core import spawn_options as so
    # The router asks the store about the requester's seat: "none" -> org key.
    monkeypatch.setattr(engines, "_store", lambda: _NoSeat())
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-KEY")
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    eng = engines.ENGINES["claude_code"]
    monkeypatch.setitem(engines.ENGINES, "claude_code",
                        engines.Engine(**{**eng.__dict__, "find_binary": lambda: str(fake)}))
    return fake


class _NoSeat:
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who):
        return {}

    def get_seat_token(self, who):
        return None

    def seat_status(self, who):
        return {}


ADMIN = "admin@example.com"   # every delegate call is FOR someone


def _src_of(argv):
    wd = next(a for a in argv if a.startswith("WorkingDirectory="))
    return Path(wd.split("=", 1)[1])


def _claude_out(result="fixed add()", is_error=False, cost=0.12):
    return json.dumps({"type": "result", "result": result, "is_error": is_error,
                       "total_cost_usd": cost})


class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_sandbox_shape_hides_everything_and_pins_egress(tmp_path):
    eng = engines.ENGINES["claude_code"]
    argv = engines.unit_argv(engine=eng, binary="/opt/x/claude", instruction="do it",
                             run_dir=tmp_path, unit="u", proxy_url="http://127.88.0.9:9",
                             env_file=tmp_path / "engine.env", user="neo-apps",
                             timeout_s=60, max_turns=5)
    props = [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]
    for p in ("TemporaryFileSystem=/root", "TemporaryFileSystem=/home",  # install-path-ok: sandbox hardening hides the host's /root and /home
              "IPAddressDeny=any", "ProtectSystem=strict", "CapabilityBoundingSet=",
              "NoNewPrivileges=yes", f"EnvironmentFile={tmp_path / 'engine.env'}",
              "Environment=HTTPS_PROXY=http://127.88.0.9:9", "BindReadOnlyPaths=/opt/x",
              f"BindPaths={tmp_path}"):
        assert p in props, p
    # An engine run reaches its proxy's /32, not every loopback service.
    assert [p for p in props if p.startswith("IPAddressAllow=")] == ["IPAddressAllow=127.88.0.9/32"]
    # Nothing of Neo's is bound in: the only writable bind is the run dir.
    assert [p for p in props if p.startswith("BindPaths=")] == [f"BindPaths={tmp_path}"]
    repo = str(Path(__file__).resolve().parents[3])
    # InaccessiblePaths= HIDES Neo's data and credentials from the run (it names
    # them on purpose); the check is that nothing of Neo's is made reachable.
    reachable = [p for p in props if not p.startswith("InaccessiblePaths=")]
    assert not any(repo in p or "credentials" in p for p in reachable)
    assert "--uid=neo-apps" in argv
    assert "bypassPermissions" in argv  # the sandbox is the boundary, never root


def test_codex_argv_writes_last_message_into_run_dir(tmp_path):
    a = engines.ENGINES["codex"].argv("codex", "job", src="/r/src", out_dir="/r",
                                      max_turns=3)
    assert a[:2] == ["codex", "exec"] and "/r/last_message.txt" in a and a[-1] == "job"


def test_delegate_returns_patch_only_and_leaves_source_untouched(repo, armed, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    seen = {}

    def launcher(argv):
        src = _src_of(argv)
        seen["src"] = src
        env_file = Path(next(p for p in argv if p.startswith("EnvironmentFile=")).split("=", 1)[1])
        seen["env"] = env_file.read_text()
        # The engine sees a clone with no way back to the source.
        seen["remotes"] = _git(src, "remote").strip()
        (src / "app.py").write_text("def add(a, b):\n    return a + b\n")
        (src / "test_app.py").write_text("from app import add\nassert add(1, 2) == 3\n")
        return _R(0, _claude_out())

    res = engines.delegate("claude_code", "fix add", repo=repo, workspace=ws,
                           user=ADMIN, launcher=launcher)
    assert res.ok and res.status == "ok", res
    assert sorted(res.files_changed) == ["app.py", "test_app.py"]
    assert res.cost_usd == pytest.approx(0.12)
    assert seen["remotes"] == ""
    assert seen["env"] == "ANTHROPIC_API_KEY=sk-test-KEY\n"
    # Source checkout untouched; the patch applies cleanly onto it.
    assert "a - b" in (repo / "app.py").read_text()
    assert _git(repo, "status", "--porcelain") == ""
    patch = Path(res.patch_path)
    assert patch.parent == ws
    _git(repo, "apply", "--check", str(patch))
    # The run dir — and with it the key file — is gone.
    assert not seen["src"].exists()
    text = res.for_model()
    assert "Nothing has been applied" in text and "verify against the patch" in text
    assert "sk-test-KEY" not in text


def test_uncommitted_source_changes_are_not_visible(repo, armed, tmp_path):
    (repo / "app.py").write_text("SECRET_WIP\n")
    seen = {}

    def launcher(argv):
        seen["body"] = (_src_of(argv) / "app.py").read_text()
        return _R(0, _claude_out("nothing to do"))

    res = engines.delegate("claude_code", "look", repo=repo, workspace=tmp_path,
                           user=ADMIN, launcher=launcher)
    assert "SECRET_WIP" not in seen["body"]
    assert res.status == "no_changes" and res.patch_path is None


def test_engine_error_and_timeout_are_reported_not_hidden(repo, armed, tmp_path):
    r = engines.delegate("claude_code", "x", repo=repo, workspace=tmp_path, user=ADMIN,
                         launcher=lambda a: _R(0, _claude_out("rate limited", is_error=True)))
    assert not r.ok and r.status == "engine_error" and "rate limited" in r.error

    def boom(argv):
        raise subprocess.TimeoutExpired(argv, 1)
    r = engines.delegate("claude_code", "x", repo=repo, workspace=tmp_path, user=ADMIN,
                         launcher=boom)
    assert r.status == "timeout"


def test_refusals_name_the_specific_reason(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(engines, "_api_key", lambda eng, user: "k")
    eng = engines.ENGINES["codex"]
    monkeypatch.setitem(engines.ENGINES, "codex",
                        engines.Engine(**{**eng.__dict__, "find_binary": lambda: None}))
    r = engines.delegate("codex", "x", repo=repo, workspace=tmp_path)
    assert r.status == "refused" and r.error == "Codex binary not installed on this host"
    assert engines.delegate("gpt-engineer", "x", repo=repo,
                            workspace=tmp_path).status == "refused"
    r = engines.delegate("claude_code", "x", repo=tmp_path, workspace=tmp_path)
    assert r.status == "refused"


def _names(tools):
    return [t["function"]["name"] for t in tools]


def test_tool_offered_only_to_open_turns_with_the_flag(armed, monkeypatch):
    monkeypatch.delenv("ECHO_CODE_ENGINES", raising=False)
    assert "delegate_code" not in _names(agent_loop._tools_for(None, ADMIN))
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    assert "delegate_code" in _names(agent_loop._tools_for(None, ADMIN))
    # Nobody to pay for it: the router refuses, so the tool is not offered.
    assert "delegate_code" not in _names(agent_loop._tools_for(None))
    assert "delegate_code" not in _names(agent_loop._tools_for({"requester": "m@x"}))


def test_guarded_turn_cannot_call_it_even_if_invented(armed, monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    monkeypatch.setattr(agent_loop, "_guard_denial", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(engines, "delegate", lambda *a, **k: called.append(1))
    out = agent_loop._run_tool("delegate_code", {"engine": "claude_code", "repo": "/x",
                                                 "instruction": "y"},
                               workspace=tmp_path, env={}, guard_ctx={"requester": "m@x"})
    assert "super-admin turns only" in out and not called
    monkeypatch.delenv("ECHO_CODE_ENGINES")
    out = agent_loop._run_tool("delegate_code", {}, workspace=tmp_path, env={})
    assert "disabled" in out and not called


def test_claude_code_credential_comes_from_the_router(monkeypatch, tmp_path):
    """The engine asks spawn_options.auth_env -- seat first, org key
    second -- and never forwards the box's own OAuth token."""
    from neo.core import spawn_options as so

    class Seat:
        def get_user(self, email):  # the router checks the requester is a user (4158 r3)
            return {"email": email}

        def seat_status(self, email):  # router seat lookup (4158 r3)
            return {"connected": False, "exhausted_until": 0}

        def get_user_settings(self, who):
            return {"seat_first": True}

        def get_seat_token(self, who):
            return "sk-ant-oat01-seat"

    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-box")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-org")
    cc = engines.ENGINES["claude_code"]
    assert engines._engine_auth(cc, "m@x", Seat()) == (
        {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-seat"}, so.SEAT_METER)
    assert engines._engine_auth(cc, "m@x", _NoSeat()) == (
        {"ANTHROPIC_API_KEY": "sk-ant-api03-org"}, so.API_METER)
    # Store outage / unknown principal: REFUSED, never the org key.
    assert engines._engine_auth(cc, "m@x", object()) == ({}, so.REFUSED_METER)
    assert engines._engine_auth(cc, None, _NoSeat()) == ({}, so.REFUSED_METER)
    # Codex never inherits an Anthropic credential.
    assert engines._engine_env(engines.ENGINES["codex"], None) == {}
    # No key anywhere: nothing -- not the box token.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-x")
    assert engines._engine_env(cc, None) == {}


def test_clone_uses_transport_not_local_copy(repo, tmp_path, monkeypatch):
    """Live smoke: the route runs as root, the repo belongs to the
    turn user, and distro git's local-clone path refused it ("dubious
    ownership") despite -c safe.directory. The clone must use the transport
    (--no-local), which honours the override."""
    seen = []
    real = engines._git

    def spy(args, cwd=None, timeout=120):
        seen.append(list(args))
        return real(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(engines, "_git", spy)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    src, sha = engines.prepare_checkout(repo, run_dir)
    clone = [a for a in seen if a and a[0] == "clone"]
    assert clone and "--no-local" in clone[0]
    assert (src / ".git").exists()


def test_clone_hands_ownership_override_to_upload_pack(repo, tmp_path, monkeypatch):
    """Second live smoke: --no-local alone still refused, because
    git strips -c overrides before spawning upload-pack on the source side.
    The override must ride on upload-pack's own command line, shell-quoted,
    and the resulting clone must still work."""
    seen = []
    real = engines._git

    def spy(args, cwd=None, timeout=120):
        seen.append(list(args))
        return real(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(engines, "_git", spy)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    src, sha = engines.prepare_checkout(repo, run_dir)
    clone = [a for a in seen if a and a[0] == "clone"][0]
    up = clone[clone.index("--upload-pack") + 1]
    assert "'safe.directory=*'" in up and up.endswith("upload-pack")
    assert (src / ".git").exists()
    r = engines._git(["rev-parse", "HEAD"], cwd=src)
    assert r.stdout.strip() == sha


def test_the_engine_run_settles_under_the_decisions_attempt_id(repo, armed, tmp_path, monkeypatch):
    """D: the delegate's ledger settle carries the attempt id
    and payer the router issued, so a re-settle is the same row."""
    from neo.core import spawn_options as so
    issued, settled = [], []
    real = so.auth_env

    def spy(*a, **k):
        d = real(*a, **k)
        issued.append(d)
        return d

    monkeypatch.setattr(so, "auth_env", spy)
    monkeypatch.setattr(so, "settle_cli_run", lambda store, **k: settled.append(k))
    ws = tmp_path / "ws"
    ws.mkdir()
    res = engines.delegate("claude_code", "fix add", repo=repo, workspace=ws, user=ADMIN,
                           launcher=lambda argv: _R(0, _claude_out()))
    assert res.ok, res
    assert len(issued) == 1 and issued[0].authorized
    assert len(settled) == 1
    assert settled[0]["attempt_id"] == issued[0].attempt_id
    assert settled[0]["payer"] == issued[0].payer


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
