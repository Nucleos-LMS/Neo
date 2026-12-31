"""seat_only SEAL — the CLI must not be able to find any credential but the seat.

Blanking ANTHROPIC_API_KEY is half of "seats only". The other half is on disk:
the service user's own ``~/.claude/.credentials.json`` (the claude.ai login the
cred-sync timer keeps fresh), ``~/.claude.json`` (may hold ``primaryApiKey``)
and ``settings.json`` (may name an ``apiKeyHelper``). Under seat_only every
launch path gets a credential-free config dir + HOME and the seat token only
via CLAUDE_CODE_OAUTH_TOKEN.

Two kinds of proof:
  * inspection — the env each launch path builds points nowhere near the
    service user's real HOME, and the dir it does point at holds no credential;
  * a subprocess with a stub ``claude`` that resolves its credential dir the
    way the bundled CLI does and reports what it could see.

Fixtures only: a temp DB, a temp HOME, example.com people. No network.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "neo" / "core"))

from neo.core import org_config as oc  # noqa: E402
from neo.core import spawn_options as so  # noqa: E402
from neo.core.storage import Store  # noqa: E402

WHO = "alex@example.com"
SEAT = "sk-ant-oat01-" + "s" * 40
ENV_KEY = "sk-ant-api03-ENVKEY" + "e" * 20
FILE_LOGIN = "FILE-LOGIN-MARKER-" + "f" * 20
HELPER_KEY = "HELPER-KEY-MARKER"
CLAUDE_JSON_KEY = "sk-ant-api03-CLAUDEJSON" + "j" * 20


@pytest.fixture()
def service_home(tmp_path, monkeypatch):
    """A fake service-user HOME carrying every on-disk credential the CLI
    could find: .credentials.json, .claude.json primaryApiKey, and a
    settings.json whose apiKeyHelper / env would mint or name a key."""
    home = tmp_path / "service-home"
    cfg = home / ".claude"
    cfg.mkdir(parents=True)
    (cfg / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": FILE_LOGIN}}))
    (home / ".claude.json").write_text(json.dumps({"primaryApiKey": CLAUDE_JSON_KEY}))
    (cfg / ".claude.json").write_text(json.dumps({"primaryApiKey": CLAUDE_JSON_KEY}))
    (cfg / "settings.json").write_text(json.dumps({
        "apiKeyHelper": f"echo {HELPER_KEY}",
        "env": {"ANTHROPIC_API_KEY": ENV_KEY},
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"PreToolUse": []},
    }))
    monkeypatch.setenv("HOME", str(home))
    for name in so.SEAL_CONFIG_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEO_SEAL_ROOT", str(tmp_path / "seal-root"))
    return home


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    (tmp_path / "creds").mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    st = Store(db)
    st.upsert_user(WHO)   # an unknown requester is refused (round-3, B)
    return st


def _seat_only(store, *, seat=True):
    oc.set("ai_billing_policy", "seat_only", db=store)
    if seat:
        store.set_seat_token(WHO, SEAT, label="t")


def _base(home):
    return {"ANTHROPIC_API_KEY": ENV_KEY, "PATH": os.environ.get("PATH", "/usr/bin"),
            "HOME": str(home)}


def _assert_sealed(env, service_home, under: Path):
    for name in ("HOME",) + so.SEAL_CONFIG_ENV:
        val = env.get(name)
        # Never EMPTY: the CLI treats an empty CLAUDE_SECURESTORAGE_CONFIG_DIR
        # as unset and falls back to $HOME/.claude.
        assert val, name
        assert str(service_home) not in val, (name, val)
        assert Path(val).resolve().is_relative_to(under.resolve()), (name, val)
    cfg = Path(env["CLAUDE_CONFIG_DIR"])
    assert env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == env["CLAUDE_CONFIG_DIR"]
    assert not (cfg / ".credentials.json").exists()
    assert not (cfg / ".claude.json").exists()
    assert not (Path(env["HOME"]) / ".claude.json").exists()
    blob = json.dumps(env)
    for leak in (ENV_KEY, FILE_LOGIN, CLAUDE_JSON_KEY):
        assert leak not in blob
    for name in so._KEY_ENV_NAMES:
        assert env[name] == ""


# ------------------------------------------------------------ inspection

def test_seat_only_env_points_at_a_sealed_workspace_home(tmp_path, service_home, store):
    _seat_only(store)
    ws = tmp_path / "ws"
    ws.mkdir()
    env, meter = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert meter == so.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    _assert_sealed(env, service_home, ws)
    # Same HOME the turn-user wrapper exports, so an isolated turn and a
    # worker turn resume the same transcript dir.
    from neo.core import turn_user as tu
    assert Path(env["HOME"]) == ws / tu.HOME_DIRNAME
    assert env[so.SEAL_MARKER_ENV] == "1"


def test_settings_carry_hooks_and_permissions_but_no_key_helper(tmp_path, service_home, store):
    _seat_only(store)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    carried = json.loads((Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json").read_text())
    assert carried["permissions"] == {"allow": ["Bash(ls:*)"]}
    assert "hooks" in carried
    assert "apiKeyHelper" not in carried and "env" not in carried
    assert HELPER_KEY not in json.dumps(carried) and ENV_KEY not in json.dumps(carried)


def _guards(service_home, text=None):
    hooks = {"PreToolUse": [{"matcher": "x", "hooks": [{"type": "command", "command": "g"}]}]}
    (service_home / ".claude" / "settings.json").write_text(text or json.dumps({"hooks": hooks}))
    return hooks


def test_a_seal_without_the_guards_gets_no_turn(tmp_path, service_home, store, monkeypatch):
    _seat_only(store)
    hooks, ws = _guards(service_home), tmp_path / "ws"
    d = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    cfg = Path(d.env["CLAUDE_CONFIG_DIR"])
    assert d.authorized and json.loads((cfg / "settings.json").read_text())["hooks"] == hooks
    # a link the turn left there is replaced, never written through
    target = tmp_path / "other.json"
    target.write_text("{}")
    (cfg / "settings.json").unlink()
    (cfg / "settings.json").symlink_to(target)
    assert so.auth_env(_base(service_home), WHO, store, workspace=ws).authorized
    assert target.read_text() == "{}"
    # nor does a folder in its place keep them out
    (cfg / "settings.json").unlink()
    (cfg / "settings.json").mkdir()
    (cfg / "settings.json" / "x").write_text("")
    assert so.auth_env(_base(service_home), WHO, store, workspace=ws).authorized
    assert json.loads((cfg / "settings.json").read_text())["hooks"] == hooks
    assert not [p for p in os.listdir(cfg) if p.startswith("settings.json.") and ".old-" not in p]
    # they cannot be written: refused, not started without them
    monkeypatch.setattr(so, "seal_dir", lambda *a: (_ for _ in ()).throw(so.SealError("no")))
    assert not so.auth_env(_base(service_home), WHO, store, workspace=ws).authorized


def test_a_broken_settings_file_gets_no_sealed_turn(tmp_path, service_home, store):
    _seat_only(store)
    _guards(service_home, "{ broken")
    d = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    assert not d.authorized and d.reason == so.REFUSE_NO_GUARDS


def test_no_workspace_seals_per_requester_owner_only(tmp_path, service_home, store):
    _seat_only(store)
    env, _ = so.auth_env(_base(service_home), WHO, store)
    root = tmp_path / "seal-root"
    _assert_sealed(env, service_home, root)
    other, _ = so.auth_env(_base(service_home), "sam@example.com", store)
    assert other["HOME"] != env["HOME"]          # one requester never shares a dir
    assert (Path(env["HOME"]).stat().st_mode & 0o077) == 0


def test_a_credentials_file_planted_in_the_seal_is_removed(tmp_path, service_home, store):
    _seat_only(store)
    ws = tmp_path / "ws"
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    cfg = Path(env["CLAUDE_CONFIG_DIR"])
    (cfg / ".credentials.json").write_text("{}")   # e.g. a turn ran `claude login`
    (Path(env["HOME"]) / ".claude.json").write_text("{}")
    env2, _ = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert env2["CLAUDE_CONFIG_DIR"] == str(cfg)
    assert not (cfg / ".credentials.json").exists()
    assert not (Path(env2["HOME"]) / ".claude.json").exists()


def test_unsealable_dir_fails_closed_to_a_nonexistent_path(tmp_path, service_home, store, monkeypatch):
    _seat_only(store)

    def boom(*a, **k):
        raise so.SealError("no")
    monkeypatch.setattr(so, "seal_dir", boom)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    for name in ("HOME",) + so.SEAL_CONFIG_ENV:
        assert env[name] and not Path(env[name]).exists()
        assert str(service_home) not in env[name]


def _assert_refused(env, service_home):
    """A refusal: no credential in the env and every HOME / config variable
    pointing at a path that does not exist (so no login file is reachable)."""
    for name in ("HOME",) + so.SEAL_CONFIG_ENV:
        val = env.get(name)
        assert val and not Path(val).exists(), (name, val)
        assert str(service_home) not in val, (name, val)
    for name in so._KEY_ENV_NAMES + (so.TOKEN_ENV,):
        assert env[name] == ""
    blob = json.dumps(env)
    for leak in (ENV_KEY, FILE_LOGIN, CLAUDE_JSON_KEY, SEAT):
        assert leak not in blob


def test_no_seat_is_refused_and_credential_free(tmp_path, service_home, store):
    _seat_only(store, seat=False)
    d = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    assert d.meter == so.SEAT_REQUIRED_METER and not d.authorized
    _assert_refused(d.env, service_home)


@pytest.mark.parametrize("policy", ["seat_then_api_key", "api_key_only"])
def test_other_policies_are_not_sealed(tmp_path, service_home, store, policy, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)     # the org key (service env)
    oc.set("ai_billing_policy", policy, db=store)
    base = _base(service_home)
    env, _ = so.auth_env(base, WHO, store, workspace=tmp_path / "ws")
    assert env["HOME"] == str(service_home)
    for name in so.SEAL_CONFIG_ENV + (so.SEAL_MARKER_ENV,):
        assert name not in env
    assert not (tmp_path / "ws").exists()          # no dir made either
    assert env["ANTHROPIC_API_KEY"] == ENV_KEY     # no seat -> the org key


# ------------------------------------------------------------ launch paths

def test_engine_turn_env_is_sealed_in_the_turn_workspace(tmp_path, service_home, store):
    """SDK sessions (neo-sessions) and the one-shot SDK runner both build
    their env in engine._turn_env; build_claude_options passes its cwd."""
    from neo.core import engine
    _seat_only(store)
    ws = tmp_path / "ws"
    env = engine._turn_env(requester=WHO, store=store, task_number=7, workspace=ws)
    # _turn_env starts from os.environ (the SDK path): the fake service HOME.
    _assert_sealed({**env, "ANTHROPIC_API_KEY": env.get("ANTHROPIC_API_KEY", "")},
                   service_home, ws)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    src = (ROOT / "neo" / "core" / "engine.py").read_text()
    assert "workspace=workspace" in src.split("def build_claude_options", 1)[1].split("\ndef ", 1)[0]


def test_scrubbed_member_turn_keeps_the_seal(tmp_path, service_home, store):
    """A non-super-admin turn's env goes through scrub_turn_env; the seal
    variables must survive it (blank would mean 'fall back to $HOME')."""
    _seat_only(store)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    scrubbed, _blanked = so.scrub_turn_env(env)
    for name in ("HOME", "XDG_CONFIG_HOME", so.SEAL_MARKER_ENV) + so.SEAL_CONFIG_ENV:
        assert scrubbed[name] == env[name]


def test_turn_user_wrapper_home_is_the_seal_home(tmp_path, service_home, store, monkeypatch):
    """The pool-account wrapper exports HOME=$ECHO_TURN_HOME and crosses sudo
    with --preserve-env: the sealed CLAUDE_CONFIG_DIR rides along and the
    HOME it sets is the same sealed dir."""
    from neo.core import turn_user as tu
    _seat_only(store)
    ws = tmp_path / "ws"
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    monkeypatch.setattr(tu, "enabled", lambda: True)
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01"])
    monkeypatch.setattr(tu, "assign", lambda st, who: "neo-turn-01")
    monkeypatch.setattr(tu, "harden", lambda: None)
    monkeypatch.setattr(tu, "grant_workspace", lambda w, u: Path(w) / tu.HOME_DIRNAME)
    monkeypatch.setattr(tu, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(tu, "bundled_cli", lambda: "/bin/true")
    kwargs = {"env": env}
    assert tu.apply(kwargs, workspace=ws, requester=WHO, store=store) == "neo-turn-01"
    out = kwargs["env"]
    assert out[tu.ENV_HOME] == out["HOME"] == str(ws / tu.HOME_DIRNAME)
    assert out["CLAUDE_CONFIG_DIR"] == env["CLAUDE_CONFIG_DIR"]
    wrapper = (ROOT / "tools" / "turn_exec.sh").read_text()
    assert "--preserve-env" in wrapper


def test_runner_cli_mode_passes_its_workspace():
    """runner.py's CLI subprocess (legacy neo_worker path, bg tasks, triage,
    Slack, voice) builds its env with auth_env(..., workspace=workspace)."""
    src = (ROOT / "neo" / "core" / "runner.py").read_text()
    call = src.split("_decision = _auth_env(", 1)[1].split(")", 1)[0]
    assert "workspace=workspace" in call


def test_cli_helpers_ask_the_router(tmp_path, service_home, store):
    """swarm_review and swarm_lanes shell out to `claude -p`; each asks THE
    router (auth_env) for its env, and a refusal is the credential-free env."""
    _seat_only(store)
    env, _ = so.auth_env(_base(service_home), WHO, store)
    _assert_sealed(env, service_home, tmp_path / "seal-root")
    for rel in ("tools/swarm_review.py", "tools/swarm_lanes.py"):
        assert "so.auth_env(" in (ROOT / rel).read_text(), rel


def test_credential_free_env_reaches_no_login(service_home):
    """What a path hands a child when it could not ask the router at all."""
    env = so.credential_free_env({**_base(service_home), "CLAUDE_CODE_OAUTH_TOKEN": "x"})
    _assert_refused(env, service_home)


# ------------------------------------------------------------ stub CLI

STUB = textwrap.dedent('''\
    #!{py}
    """Resolve credentials the way the bundled Claude CLI does and report."""
    import json, os, pathlib
    home = pathlib.Path(os.environ.get("HOME") or os.path.expanduser("~"))
    sec = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR") or ""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    cred_dir = pathlib.Path(sec) if sec else (pathlib.Path(cfg) if cfg else home / ".claude")
    conf_dir = pathlib.Path(cfg) if cfg else home / ".claude"
    seen = {{}}
    f = cred_dir / ".credentials.json"
    seen["file_login"] = f.read_text() if f.is_file() else None
    cj = (conf_dir / ".claude.json") if cfg else (home / ".claude.json")
    seen["claude_json"] = cj.read_text() if cj.is_file() else None
    s = conf_dir / "settings.json"
    seen["settings"] = s.read_text() if s.is_file() else None
    seen["oauth_env"] = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or None
    seen["api_key_env"] = os.environ.get("ANTHROPIC_API_KEY") or None
    seen["auth_token_env"] = os.environ.get("ANTHROPIC_AUTH_TOKEN") or None
    print(json.dumps(seen))
''')


def _stub(tmp_path) -> Path:
    p = tmp_path / "bin" / "claude"
    p.parent.mkdir(exist_ok=True)
    p.write_text(STUB.format(py=sys.executable))
    p.chmod(0o755)
    return p


def _run_stub(stub, env):
    # The SDK launches with {**os.environ, **options.env}: merge the same way
    # so a popped (rather than blanked) name would show up here.
    merged = {**os.environ, **env}
    out = subprocess.run([str(stub), "-p", "hi"], env=merged, capture_output=True,
                         text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_stub_cli_sees_only_the_seat(tmp_path, service_home, store, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)       # the service unit's key
    _seat_only(store)
    stub = _stub(tmp_path)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    seen = _run_stub(stub, env)
    assert seen["file_login"] is None
    assert seen["claude_json"] is None
    assert seen["api_key_env"] is None and seen["auth_token_env"] is None
    assert seen["oauth_env"] == SEAT
    assert HELPER_KEY not in (seen["settings"] or "")


def test_stub_cli_control_sees_the_file_login_raw(tmp_path, service_home):
    """Control: launched WITHOUT the router the same stub DOES find the
    service user's file login — so the results here are the router working,
    not the stub being blind."""
    stub = _stub(tmp_path)
    seen = _run_stub(stub, {"PATH": os.environ.get("PATH", "/usr/bin"),
                            "HOME": str(service_home)})
    assert FILE_LOGIN in (seen["file_login"] or "")


@pytest.mark.parametrize("case", ["no_seat_no_key", "unknown_principal", "store_outage"])
def test_stub_cli_refused_default_policy_sees_no_login(tmp_path, service_home, store,
                                                       monkeypatch, case):
    """Default policy, a populated ~/.claude login on disk, and NO authorised
    payer: the env the router hands back reaches neither a key nor the file
    login (the login file is never a fallback payer)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(so, "org_api_key", lambda: "")
    base = {"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(service_home)}
    if case == "no_seat_no_key":
        d = so.auth_env(base, WHO, store)
    elif case == "unknown_principal":
        d = so.auth_env(base, None, store)
    else:
        d = so.auth_env(base, WHO, object())
    assert not d.authorized
    seen = _run_stub(_stub(tmp_path), d.env)
    assert seen["file_login"] is None and seen["claude_json"] is None
    assert all(seen[k] is None for k in ("oauth_env", "api_key_env", "auth_token_env"))


def test_stub_cli_no_seat_sees_nothing(tmp_path, service_home, store, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)
    _seat_only(store, seat=False)
    stub = _stub(tmp_path)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=tmp_path / "ws")
    seen = _run_stub(stub, env)
    assert all(seen[k] is None for k in
               ("file_login", "claude_json", "oauth_env", "api_key_env", "auth_token_env"))


# ------------------------------------------- what an earlier turn left behind

def test_a_turns_own_settings_file_does_not_stay(tmp_path, service_home, store):
    """The sealed folder is the turn's to write: a link there would send Neo's
    write elsewhere, and a file Neo may not change would keep its guards out."""
    _seat_only(store)
    ws = tmp_path / "ws"
    cfg = ws / so.SEAL_DIRNAME / ".claude"
    cfg.mkdir(parents=True)
    other = tmp_path / "other.json"
    other.write_text("mine")
    (cfg / "settings.json").symlink_to(other)
    so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert other.read_text() == "mine"
    (cfg / "settings.json").write_text("{}")
    (cfg / "settings.json").chmod(0o400)
    so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert "hooks" in json.loads((cfg / "settings.json").read_text())


@pytest.mark.parametrize("which", [so.SEAL_DIRNAME, so.SEAL_DIRNAME + "/.claude"])
@pytest.mark.parametrize("how", ["link", "other owner"])
def test_a_folder_a_turn_put_in_place_of_the_sealed_one_is_set_aside(
        tmp_path, service_home, store, monkeypatch, which, how):
    _seat_only(store)
    ws, away = tmp_path / "ws", tmp_path / "away"
    away.mkdir()
    (ws / so.SEAL_DIRNAME).mkdir(parents=True)
    spot = ws / which
    if spot.exists():
        spot.rmdir()
    if how == "link":
        spot.symlink_to(away)
    else:
        spot.mkdir()
        (spot / "kept.txt").write_text("k")
        ino, real = spot.stat().st_ino, os.fstat

        def fstat(fd):
            st = real(fd)
            if st.st_ino != ino:
                return st
            return os.stat_result([*st[:4], st.st_uid + 1, *st[5:10]])
        monkeypatch.setattr(so.os, "fstat", fstat)
    env, _ = so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert Path(env["CLAUDE_CONFIG_DIR"]) == ws / so.SEAL_DIRNAME / ".claude"
    assert not spot.is_symlink() and list(away.iterdir()) == []
    aside = [p for p in spot.parent.iterdir() if ".old-" in p.name]
    assert len(aside) == 1 and (how == "link" or (aside[0] / "kept.txt").exists())
    assert "hooks" in json.loads((Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json").read_text())


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_a_turn_cannot_leave_a_switch_for_the_guards_behind(tmp_path, service_home, store, name):
    """Also when the service user has no settings file of its own to copy."""
    _seat_only(store)
    (service_home / ".claude" / "settings.json").unlink(missing_ok=True)
    ws = tmp_path / "ws"
    cfg = ws / so.SEAL_DIRNAME / ".claude"
    cfg.mkdir(parents=True)
    (cfg / name).write_text('{"disableAllHooks": true}')
    assert so.auth_env(_base(service_home), WHO, store, workspace=ws).authorized
    assert not (cfg / name).exists()


@pytest.mark.parametrize("which", [so.SEAL_DIRNAME, so.SEAL_DIRNAME + "/.claude"])
def test_a_folder_swapped_while_neo_works_in_it_sends_nothing_elsewhere(
        tmp_path, service_home, store, monkeypatch, which):
    _seat_only(store)
    _guards(service_home)
    ws, away = tmp_path / "ws", tmp_path / "away"
    (away / ".claude").mkdir(parents=True)
    for d in (away, away / ".claude"):
        for n in ("settings.json", ".credentials.json", ".claude.json"):
            (d / n).write_text("theirs")
    (ws / so.SEAL_DIRNAME / ".claude").mkdir(parents=True)
    spot, real = ws / which, os.unlink

    def unlink(*a, **kw):
        if not spot.is_symlink():
            spot.rename(ws / "moved")
            spot.symlink_to(away if which == so.SEAL_DIRNAME else away / ".claude")
        return real(*a, **kw)
    monkeypatch.setattr(so.os, "unlink", unlink)
    so.auth_env(_base(service_home), WHO, store, workspace=ws)
    assert spot.is_symlink()
    assert {p.read_text() for p in away.rglob("*.json")} == {"theirs"}
    assert len(list(away.rglob("*.json"))) == 6


def test_two_turns_sealed_at_once_both_get_the_guards(tmp_path, service_home, store):
    from concurrent.futures import ThreadPoolExecutor
    _seat_only(store)
    _guards(service_home)
    env, ws = _base(service_home), tmp_path / "ws"
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda _: so.auth_env(env, WHO, store, workspace=ws).authorized, range(80)))
    assert all(got)


def test_a_seal_that_fails_leaves_no_piece_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(so.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(so.SealError):
        so.seal_dir(WHO, tmp_path / "ws", {"hooks": {}})
    assert not [p for p in (tmp_path / "ws/.home/.claude").iterdir() if ".old-" not in p.name]
